import asyncio
import base64
import hashlib
import hmac
import html
import json
import re
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, Update, BotCommand
from fastapi import FastAPI, Request, HTTPException
from dotenv import load_dotenv
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError
from sqlalchemy import create_engine, String, Text, DateTime, ForeignKey, Integer, BigInteger, select, func, text as sql_text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./antik_assistant.db")
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or 0)
DISABLE_TELEGRAM_WEBHOOK = os.getenv("DISABLE_TELEGRAM_WEBHOOK", "false").lower() in ("1", "true", "yes")
if not DISABLE_TELEGRAM_WEBHOOK and (not BOT_TOKEN or ADMIN_ID <= 0):
    raise RuntimeError("BOT_TOKEN and ADMIN_TELEGRAM_ID are required unless DISABLE_TELEGRAM_WEBHOOK=true")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://") and "+psycopg" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
Session = sessionmaker(engine, expire_on_commit=False)

class Base(DeclarativeBase):
    pass

class Folder(Base):
    __tablename__ = "folders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    display_name: Mapped[str] = mapped_column(String(160), default="Новый диалог")
    notes: Mapped[str] = mapped_column(Text, default="")
    folder_id: Mapped[Optional[int]] = mapped_column(ForeignKey("folders.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active")
    meeting_offer_status: Mapped[str] = mapped_column(String(32), default="none")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="contact", cascade="all, delete-orphan")

class ChatMessage(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    direction: Mapped[str] = mapped_column(String(16), default="incoming")
    body: Mapped[str] = mapped_column(Text)
    telegram_file_id: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    media_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    contact: Mapped[Contact] = relationship(back_populates="messages")

class Meeting(Base):
    __tablename__ = "meetings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    contact_id: Mapped[Optional[int]] = mapped_column(ForeignKey("contacts.id"), nullable=True)
    description: Mapped[str] = mapped_column(String(300))
    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="planned")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class UserState(Base):
    __tablename__ = "user_states"
    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    active_contact_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pending_action: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

class ProcessedUpdate(Base):
    __tablename__ = "processed_updates"
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

Base.metadata.create_all(engine)
if engine.dialect.name == "postgresql":
    with engine.begin() as conn:
        for table in ("contacts", "messages", "meetings", "folders", "user_states"):
            conn.execute(sql_text(f"ALTER TABLE {table} ALTER COLUMN owner_id TYPE BIGINT USING owner_id::BIGINT"))
        conn.execute(sql_text("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS folder_id INTEGER NULL REFERENCES folders(id)"))
        conn.execute(sql_text("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS status VARCHAR(32) NOT NULL DEFAULT 'active'"))
        conn.execute(sql_text("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS meeting_offer_status VARCHAR(32) NOT NULL DEFAULT 'none'"))
        conn.execute(sql_text("ALTER TABLE messages ADD COLUMN IF NOT EXISTS telegram_file_id VARCHAR(500) NULL"))
        conn.execute(sql_text("ALTER TABLE messages ADD COLUMN IF NOT EXISTS media_type VARCHAR(32) NULL"))
        conn.execute(sql_text("ALTER TABLE user_states ADD COLUMN IF NOT EXISTS pending_action VARCHAR(32) NULL"))

bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()
api = FastAPI(title="Antik AI Assistant")
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

def allowed(uid: int) -> bool:
    return uid == ADMIN_ID

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])

def main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Мои чаты"), KeyboardButton(text="Папки")],
            [KeyboardButton(text="Новая карточка"), KeyboardButton(text="Новая папка")],
            [KeyboardButton(text="Статистика"), KeyboardButton(text="Встречи")],
            [KeyboardButton(text="Текущая карточка"), KeyboardButton(text="Помощь")],
        ], resize_keyboard=True, is_persistent=True, input_field_placeholder="Выберите действие"
    )

def get_active(uid: int) -> Optional[int]:
    with Session() as db:
        state = db.get(UserState, uid)
        return state.active_contact_id if state else None

def set_active(uid: int, cid: Optional[int]):
    with Session() as db:
        state = db.get(UserState, uid)
        if state is None:
            state = UserState(owner_id=uid, active_contact_id=cid)
            db.add(state)
        else:
            state.active_contact_id = cid
        db.commit()

def set_pending_action(uid: int, action: Optional[str]):
    with Session() as db:
        state = db.get(UserState, uid)
        if state is None:
            state = UserState(owner_id=uid, pending_action=action)
            db.add(state)
        else:
            state.pending_action = action
        db.commit()

def get_pending_action(uid: int) -> Optional[str]:
    with Session() as db:
        state = db.get(UserState, uid)
        return state.pending_action if state else None

def ensure_default_folder(uid: int) -> int:
    with Session() as db:
        folder = db.scalar(select(Folder).where(Folder.owner_id == uid, Folder.name == "Новые"))
        if folder is None:
            folder = Folder(owner_id=uid, name="Новые")
            db.add(folder)
            db.commit()
            db.refresh(folder)
        return folder.id

def create_contact(uid: int, name: str) -> int:
    fid = ensure_default_folder(uid)
    with Session() as db:
        c = Contact(owner_id=uid, display_name=name[:160], folder_id=fid)
        db.add(c)
        db.commit()
        db.refresh(c)
        return c.id

def save_to_contact(uid: int, cid: int, body: str, file_id=None, media_type=None):
    with Session() as db:
        c = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == uid))
        if c is None:
            return False
        message = ChatMessage(owner_id=uid, contact_id=cid, body=body[:12000],
                              telegram_file_id=file_id, media_type=media_type)
        db.add(message)
        db.commit()
        db.refresh(message)
        return message.id

def get_contact_history(uid: int, cid: int, limit=50) -> str:
    with Session() as db:
        rows = db.scalars(select(ChatMessage).where(
            ChatMessage.owner_id == uid, ChatMessage.contact_id == cid
        ).order_by(ChatMessage.created_at.desc()).limit(limit)).all()
    return "\n".join(x.body for x in reversed(rows))

class AIProviderError(Exception):
    pass

def ai_generate(parts: list[dict], system_instruction: str = "") -> str:
    if not OPENROUTER_API_KEY:
        raise AIProviderError("Не задан OPENROUTER_API_KEY в Railway Variables.")
    content = []
    for part in parts:
        if "text" in part:
            content.append({"type": "text", "text": part["text"]})
        elif "image_url" in part:
            content.append(part)
    messages = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": content})
    payload = {"model": OPENROUTER_MODEL, "messages": messages, "temperature": 0.3}
    request = URLRequest(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "HTTP-Referer": "https://antik-ai-assistant",
            "X-Title": "Antik AI Assistant",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=90) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            error_body = json.loads(exc.read().decode("utf-8"))
            detail = error_body.get("error", {}).get("message", str(exc))
        except Exception:
            detail = str(exc)
        raise AIProviderError(f"OpenRouter API HTTP {exc.code}: {detail}") from exc
    except (URLError, TimeoutError) as exc:
        raise AIProviderError(f"Не удалось подключиться к OpenRouter API: {exc}") from exc
    try:
        answer = result["choices"][0]["message"]["content"]
        if isinstance(answer, list):
            answer = "".join(x.get("text", "") for x in answer if isinstance(x, dict))
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("empty response")
        return answer.strip()
    except (KeyError, IndexError, TypeError, ValueError):
        detail = result.get("error", {}).get("message", "") if isinstance(result, dict) else ""
        raise AIProviderError(f"OpenRouter вернул пустой или неожиданный ответ. {detail}".strip())

def analyze_text(text: str, extra_parts: Optional[list[dict]] = None) -> str:
    instructions = (
        "Ты — персональный аналитик переписки и редактор ответов. Отвечай по-русски, конкретно и без воды. "
        "Учитывай всю переданную историю, а не только последнее сообщение. Не выдумывай факты, "
        "не выдавай догадки за достоверные выводы и не приписывай собеседнику чувства. "
        "Не предлагай давление, манипуляции, обман или навязчивость. Никогда не отправляй сообщения "
        "от имени пользователя. Формулируй готовые ответы естественно, как реальное сообщение в чате. "
        "В самом конце обязательно добавь отдельную служебную строку строго в формате "
        "INVITE_DETECTED=YES или INVITE_DETECTED=NO. Она не является частью пользовательского ответа. "
        "YES ставь только если в переписке есть конкретное предложение встретиться/посетить антикинотеатр "
        "или явный ответ на такое предложение; простое упоминание заведения или общие разговоры о встречах не подходят."
    )
    prompt = (
        "Разбери переписку и выдай результат строго в понятной структуре:\n"
        "1. КОНТЕКСТ — кратко, что происходит и на каком этапе диалог.\n"
        "2. ПОСЛЕДНЕЕ СООБЩЕНИЕ — что собеседник буквально сообщает или спрашивает.\n"
        "3. СИГНАЛЫ И ИНТЕРЕС — какие выводы подтверждаются перепиской; отдельно помечай предположения и степень уверенности.\n"
        "4. ЧТО ДЕЛАТЬ ДАЛЬШЕ — конкретная тактика и почему она уместна сейчас.\n"
        "5. ЛУЧШИЙ ОТВЕТ — один готовый текст для отправки, без кавычек и пояснений внутри текста.\n"
        "6. АЛЬТЕРНАТИВЫ — ещё два готовых ответа с разной подачей, если это уместно.\n"
        "7. ЧТО МОЖЕТ БЫТЬ ДАЛЬШЕ — вероятные варианты реакции и краткие варианты ответов на них. Не выдавай прогноз за факт.\n"
        "8. ЧЕГО ИЗБЕГАТЬ — конкретные ошибки в текущей ситуации.\n"
        "9. ПРЕДЛОЖЕНИЕ ВСТРЕЧИ — укажи, есть ли явное предложение встретиться именно в антикинотеатре и согласился ли собеседник.\n"
        "Если приложено изображение переписки, сначала добавь блок "
        "сначала напечатай отдельную строку OCR_BEGIN, затем точно перепиши читаемые сообщения, сохраняя порядок и авторов, "
        "после чего напечатай отдельную строку OCR_END. Нечитаемые фрагменты обозначь [неразборчиво]. "
        "После OCR_END выполни анализ по пунктам выше. "
        "Не выдумывай отсутствующие сообщения.\n"
        "Если контекста недостаточно, прямо укажи, чего не хватает, но всё равно предложи наиболее уместный ответ.\n"
        "История переписки:\n" + text
    )
    parts = [{"text": prompt}]
    if extra_parts:
        parts.extend(extra_parts)
    return ai_generate(parts, instructions)


def split_analysis_result(raw: str) -> tuple[str, bool, str]:
    invite = False
    lines = raw.splitlines()
    if lines and lines[-1].strip() in ("INVITE_DETECTED=YES", "INVITE_DETECTED=NO"):
        invite = lines[-1].strip() == "INVITE_DETECTED=YES"
        lines = lines[:-1]
    display = "\n".join(lines).strip()
    recognized = ""
    if "OCR_BEGIN" in display and "OCR_END" in display:
        before, tail = display.split("OCR_BEGIN", 1)
        recognized, after = tail.split("OCR_END", 1)
        recognized = recognized.strip()
        display = (before.strip() + "\n\n" + after.strip()).strip()
    return display, invite, recognized

def format_analysis_html(raw: str) -> list[str]:
    """Normalize AI output and render each numbered section as its own Telegram blockquote."""
    labels = {
        "КОНТЕКСТ", "ПОСЛЕДНЕЕ СООБЩЕНИЕ", "СИГНАЛЫ И ИНТЕРЕС",
        "ЧТО ДЕЛАТЬ ДАЛЬШЕ", "ЛУЧШИЙ ОТВЕТ", "АЛЬТЕРНАТИВЫ",
        "ЧТО МОЖЕТ БЫТЬ ДАЛЬШЕ", "ЧЕГО ИЗБЕГАТЬ", "ПРЕДЛОЖЕНИЕ ВСТРЕЧИ",
        "ГЛАВНЫЙ РЕЗУЛЬТАТ", "ЧТО МЫ ОБНАРУЖИЛИ", "НА ЧТО ОБРАТИТЬ ВНИМАНИЕ",
        "РЕКОМЕНДАЦИЯ AI",
    }

    # Some model responses contain literal backslash-n sequences instead of line breaks.
    text = (raw or "").replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()

    sections = []
    current_title = None
    current_lines = []
    header_re = re.compile(
        r"^\s*(?:\d{1,2}[.)]\s*)?([А-ЯЁA-Z][А-ЯЁA-Z0-9 _/-]{2,}?)\s*[—:-]\s*(.*)$",
        re.IGNORECASE,
    )

    for line in text.split("\n"):
        match = header_re.match(line.strip())
        title = match.group(1).strip().upper() if match else None
        if title in labels:
            if current_title or any(item.strip() for item in current_lines):
                sections.append((current_title, current_lines))
            current_title = title
            current_lines = [match.group(2).strip()] if match.group(2).strip() else []
        else:
            current_lines.append(line)

    if current_title or any(item.strip() for item in current_lines):
        sections.append((current_title, current_lines))

    # If the model changes its headings, retain readable paragraphs rather than losing content.
    if not any(title for title, _ in sections):
        sections = [(None, text.split("\n"))]

    chunks = ["<b>✦ ANTIK AI</b>\n<b>Ваш анализ готов</b>"]
    for title, lines in sections:
        body = "\n".join(lines).strip()
        if not title and not body:
            continue
        heading = f"◆ <b>{html.escape(title or 'АНАЛИЗ')}</b>"
        if body:
            paragraphs = [part.strip() for part in re.split(r"\n\s*\n", body) if part.strip()]
            # One quote per section; Telegram renders real line breaks inside blockquotes.
            quote_body = "\n".join(html.escape(part) for part in paragraphs)
            chunks.append(heading + "\n<blockquote>" + quote_body + "</blockquote>")
        else:
            chunks.append(heading)

    chunks.append("<i>ANTIK AI · Интеллектуальный анализ</i>")

    result = []
    current = ""
    for block in chunks:
        candidate = (current + "\n\n" + block).strip() if current else block
        if len(candidate) > 3900 and current:
            result.append(current)
            current = block
        else:
            current = candidate
    if current:
        result.append(current)
    return result


async def send_long(message: Message, text: str):
    for chunk in format_analysis_html(text):
        await message.answer(chunk, parse_mode="HTML")

def card_keyboard(cid: int):
    return kb([
        [("Открыть переписку", f"open:{cid}"), ("Анализ ИИ", f"analyze:{cid}")],
        [("Переместить в папку", f"move:{cid}"), ("Архивировать", f"archive:{cid}")],
        [("К списку чатов", "chats")]
    ])

async def receive_payload(m: Message, body: str, file_id=None, media_type=None, image_part=None):
    uid = m.from_user.id
    cid = get_active(uid)
    if not cid:
        await m.answer("Сначала откройте карточку клиента в разделе «Мои чаты» или создайте её кнопкой «Новая карточка».")
        return
    message_id = save_to_contact(uid, cid, body, file_id, media_type)
    if not message_id:
        set_active(uid, None)
        await m.answer("Активная карточка не найдена. Выберите чат заново.")
        return
    await m.answer(f"Добавлено в карточку #{cid}. Анализирую переписку с учётом предыдущего контекста…")
    history = get_contact_history(uid, cid)
    try:
        extra_parts = [image_part] if image_part else None
        raw_result = await asyncio.to_thread(analyze_text, history, extra_parts)
        result, invited, recognized = split_analysis_result(raw_result)
        if recognized and image_part:
            with Session() as db:
                saved = db.scalar(select(ChatMessage).where(
                    ChatMessage.id == message_id, ChatMessage.owner_id == uid,
                    ChatMessage.contact_id == cid
                ))
                if saved:
                    saved.body = ("[Текст со скриншота]\n" + recognized)[:12000]
                    db.commit()
        await send_long(m, result or "Анализ завершён, но модель не вернула текстовый результат.")
    except AIProviderError as exc:
        logging.exception("OpenRouter API request failed")
        await m.answer(f"Ошибка OpenRouter API: {exc}")
        return
    except Exception as e:
        await m.answer(f"Не удалось выполнить анализ: {type(e).__name__}. Сообщение сохранено в карточке; после исправления API можно запустить «Анализ ИИ».")
        return
    if invited:
        with Session() as db:
            contact = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == uid))
            if contact and contact.meeting_offer_status == "none":
                contact.meeting_offer_status = "pending"
                db.commit()
                await m.answer("В переписке обнаружено возможное предложение встречи в антикинотеатре. Подтвердите результат разговора:",
                               reply_markup=kb([[( "Клиент согласился", f"invite_yes:{cid}"),
                                                 ("Клиент не согласился", f"invite_no:{cid}")]]))


async def image_to_part(m: Message) -> dict:
    photo = m.photo[-1]
    file = await bot.get_file(photo.file_id)
    data = await bot.download_file(file.file_path)
    encoded = base64.b64encode(data.read()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}

@dp.message(CommandStart())
async def start(m: Message):
    if not allowed(m.from_user.id):
        await m.answer("Доступ закрыт.")
        return
    await m.answer("Antik AI Assistant — карточки переписок и аналитика. Передавайте только данные, которые вправе обрабатывать. Бот не читает личные чаты автоматически и не отправляет ответы собеседникам.\n\nВсе основные действия доступны кнопками внизу.", reply_markup=main_menu())

@dp.message(Command("menu"))
async def menu_cmd(m: Message):
    if allowed(m.from_user.id):
        await m.answer("Главное меню. Используйте кнопки клавиатуры или команды через /.", reply_markup=main_menu())

@dp.message(Command("new"))
async def new_chat(m: Message):
    if not allowed(m.from_user.id):
        return
    name = (m.text or "").partition(" ")[2].strip() or "Новый клиент"
    cid = create_contact(m.from_user.id, name)
    set_active(m.from_user.id, cid)
    set_pending_action(m.from_user.id, None)
    await m.answer(f"Создана карточка «{name[:160]}». Теперь пересылайте сообщения или отправляйте скриншоты сюда. Карточка #{cid}.", reply_markup=main_menu())
    await m.answer("Управление карточкой:", reply_markup=card_keyboard(cid))

@dp.message(Command("folder"))
async def new_folder(m: Message):
    if not allowed(m.from_user.id):
        return
    name = (m.text or "").partition(" ")[2].strip()
    if not name:
        await m.answer("Формат: /folder Название или используйте кнопку «Новая папка».")
        return
    with Session() as db:
        exists = db.scalar(select(Folder).where(Folder.owner_id == m.from_user.id, Folder.name == name[:100]))
        if exists:
            await m.answer("Такая папка уже есть.")
            return
        db.add(Folder(owner_id=m.from_user.id, name=name[:100]))
        db.commit()
    await m.answer(f"Папка «{name[:100]}» создана.", reply_markup=main_menu())

@dp.message(Command("clear"))
async def clear(m: Message):
    if not allowed(m.from_user.id):
        return
    await m.answer("Удаление всех карточек и переписок отключено через одну команду для защиты от случайной потери данных. Удаляйте карточки по одной через архив и отдельное подтверждение.")

@dp.message(F.text == "Новая карточка")
async def keyboard_new_card(m: Message):
    if not allowed(m.from_user.id):
        return
    set_pending_action(m.from_user.id, "new_contact")
    await m.answer("Введите имя или название клиента одним сообщением. Для отмены нажмите «Помощь».")


@dp.message(F.text == "Новая папка")
async def keyboard_new_folder(m: Message):
    if not allowed(m.from_user.id):
        return
    set_pending_action(m.from_user.id, "new_folder")
    await m.answer("Введите название новой папки.")


@dp.message(F.text == "Текущая карточка")
async def keyboard_current_card(m: Message):
    if not allowed(m.from_user.id):
        return
    cid = get_active(m.from_user.id)
    if cid:
        await m.answer(f"Активная карточка #{cid}", reply_markup=card_keyboard(cid))
    else:
        await m.answer("Активная карточка не выбрана. Откройте чат в разделе «Мои чаты».")


def build_chats_view(uid: int):
    with Session() as db:
        rows = db.scalars(
            select(Contact).where(
                Contact.owner_id == uid, Contact.status == "active"
            ).order_by(Contact.id.desc()).limit(30)
        ).all()
        active_id = (db.get(UserState, uid).active_contact_id
                     if db.get(UserState, uid) else None)
        if not rows:
            return "Активных карточек пока нет. Нажмите «Новая карточка».", None
        buttons = []
        for contact in rows:
            label = f"#{contact.id} · {contact.display_name}"
            if contact.id == active_id:
                label = "✓ " + label
            buttons.append([InlineKeyboardButton(
                text=label[:60], callback_data=f"open:{contact.id}"
            )])
    return "Все чаты — выберите нужную карточку кнопкой ниже:", InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(F.text == "Мои чаты")
async def keyboard_chats(m: Message):
    if not allowed(m.from_user.id):
        return
    text, markup = build_chats_view(m.from_user.id)
    await m.answer(text, reply_markup=markup or main_menu())


@dp.message(F.text == "Папки")
async def keyboard_folders(m: Message):
    if not allowed(m.from_user.id):
        return
    with Session() as db:
        rows = db.scalars(select(Folder).where(Folder.owner_id == m.from_user.id).order_by(Folder.id)).all()
    if not rows:
        ensure_default_folder(m.from_user.id)
        with Session() as db:
            rows = db.scalars(select(Folder).where(Folder.owner_id == m.from_user.id)).all()
    for folder in rows:
        with Session() as db:
            count = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == m.from_user.id, Contact.folder_id == folder.id, Contact.status == "active")) or 0
        await m.answer(f"Папка «{folder.name}» · {count} карточек", reply_markup=kb([[("Открыть папку", f"folder:{folder.id}")]]))


@dp.message(F.text == "Статистика")
async def keyboard_stats(m: Message):
    if not allowed(m.from_user.id):
        return
    with Session() as db:
        contacts_count = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == m.from_user.id)) or 0
        messages_count = db.scalar(select(func.count(ChatMessage.id)).where(ChatMessage.owner_id == m.from_user.id)) or 0
        accepted = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == m.from_user.id, Contact.meeting_offer_status == "accepted")) or 0
        declined = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == m.from_user.id, Contact.meeting_offer_status == "declined")) or 0
        planned = db.scalar(select(func.count(Meeting.id)).where(Meeting.owner_id == m.from_user.id, Meeting.status == "planned")) or 0
        done = db.scalar(select(func.count(Meeting.id)).where(Meeting.owner_id == m.from_user.id, Meeting.status == "completed")) or 0
    total = accepted + declined
    rate = round(accepted * 100 / total, 1) if total else 0
    await m.answer(f"Статистика\nКлиентов: {contacts_count}\nСообщений: {messages_count}\nСогласились: {accepted}\nОтказались: {declined}\nКонверсия: {rate}%\nЗапланировано: {planned}\nСостоялось: {done}")


@dp.message(F.text == "Встречи")
async def keyboard_meetings(m: Message):
    if not allowed(m.from_user.id):
        return
    with Session() as db:
        rows = db.scalars(select(Meeting).where(Meeting.owner_id == m.from_user.id).order_by(Meeting.id.desc()).limit(30)).all()
    if not rows:
        await m.answer("Пока встреч нет.")
        return
    for x in rows:
        with Session() as db:
            contact = db.get(Contact, x.contact_id) if x.contact_id else None
        await m.answer(f"Встреча #{x.id} · {contact.display_name if contact else 'Клиент'}\nСтатус: {x.status}",
            reply_markup=kb([[("Состоялась", f"meeting_done:{x.id}"), ("Отменена", f"meeting_cancel:{x.id}"), ("Не пришёл", f"meeting_missed:{x.id}")]]))


@dp.message(F.text == "Помощь")
async def keyboard_help(m: Message):
    if not allowed(m.from_user.id):
        return
    set_pending_action(m.from_user.id, None)
    await m.answer("Кнопки внизу открывают разделы. Для добавления переписки сначала создайте карточку или откройте существующую, затем пересылайте сообщения или отправляйте скриншоты. «Текущая карточка» показывает, куда будут сохранены новые материалы.", reply_markup=main_menu())


@dp.message(F.text)
async def keyboard_text_input(m: Message):
    if not allowed(m.from_user.id) or (m.text or "").startswith("/"):
        return
    action = get_pending_action(m.from_user.id)
    if action == "new_contact":
        name = (m.text or "").strip()
        if not name:
            await m.answer("Введите непустое имя клиента.")
            return
        cid = create_contact(m.from_user.id, name)
        set_active(m.from_user.id, cid)
        set_pending_action(m.from_user.id, None)
        await m.answer(f"Карточка «{name[:160]}» создана и выбрана активной. Теперь можно пересылать сюда сообщения и отправлять скриншоты.", reply_markup=main_menu())
        await m.answer("Управление карточкой:", reply_markup=card_keyboard(cid))
        return
    if action == "new_folder":
        name = (m.text or "").strip()
        if not name:
            await m.answer("Введите непустое название папки.")
            return
        with Session() as db:
            exists = db.scalar(select(Folder).where(Folder.owner_id == m.from_user.id, Folder.name == name[:100]))
            if exists:
                await m.answer("Такая папка уже существует. Введите другое название.")
                return
            db.add(Folder(owner_id=m.from_user.id, name=name[:100]))
            db.commit()
        set_pending_action(m.from_user.id, None)
        await m.answer(f"Папка «{name[:100]}» создана.", reply_markup=main_menu())
        return
    # Обычный текст вне режима создания сохраняем в активную карточку.
    await receive_payload(m, m.text or "")


@dp.message(F.photo)
async def photo_message(m: Message):
    if not allowed(m.from_user.id):
        return
    if not get_active(m.from_user.id):
        await m.answer("Сначала создайте карточку или выберите существующую в разделе «Мои чаты», затем отправьте скриншот.")
        return
    await m.answer("Обрабатываю скриншот и анализирую переписку одним запросом…")
    try:
        image_part = await image_to_part(m)
        await receive_payload(
            m, "[Скриншот переписки — распознавание выполняется вместе с анализом]",
            m.photo[-1].file_id, "photo", image_part=image_part
        )
    except GeminiAPIError as exc:
        logging.exception("Gemini API image request failed")
        await m.answer(f"Ошибка Gemini API: {exc}")
    except Exception as e:
        await m.answer(f"Не удалось обработать изображение: {type(e).__name__}. Проверьте API и попробуйте ещё раз.")


@dp.message(F.forward_origin)
async def forwarded(m: Message):
    if not allowed(m.from_user.id):
        return
    body = m.text or m.caption or "[Пересланное сообщение без текста]"
    await receive_payload(m, body)

@dp.message(F.text)
async def plain_text(m: Message):
    if not allowed(m.from_user.id) or (m.text or "").startswith("/"):
        return
    await receive_payload(m, m.text)

@dp.callback_query(F.data == "chats")
async def chats(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    text, markup = build_chats_view(c.from_user.id)
    if markup:
        await c.message.edit_text(text, reply_markup=markup)
    else:
        await c.message.answer(text, reply_markup=main_menu())

@dp.callback_query(F.data == "folders")
async def folders(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    with Session() as db:
        rows = db.scalars(select(Folder).where(Folder.owner_id == c.from_user.id).order_by(Folder.id)).all()
    if not rows:
        ensure_default_folder(c.from_user.id)
        with Session() as db:
            rows = db.scalars(select(Folder).where(Folder.owner_id == c.from_user.id)).all()
    for folder in rows:
        with Session() as db:
            count = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == c.from_user.id, Contact.folder_id == folder.id, Contact.status == "active")) or 0
        await c.message.answer(f"📁 {folder.name} · {count} карточек", reply_markup=kb([[("Открыть папку", f"folder:{folder.id}")]]))
    await c.message.answer("Создать папку можно кнопкой «Новая папка» внизу.", reply_markup=main_menu())

@dp.callback_query(F.data.startswith("folder:"))
async def open_folder(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    fid = int(c.data.split(":")[1])
    with Session() as db:
        folder = db.scalar(select(Folder).where(Folder.id == fid, Folder.owner_id == c.from_user.id))
        rows = db.scalars(select(Contact).where(Contact.folder_id == fid, Contact.owner_id == c.from_user.id, Contact.status == "active")).all()
    if not folder:
        return
    await c.message.answer(f"Папка «{folder.name}»")
    for x in rows:
        await c.message.answer(f"#{x.id} — {x.display_name}", reply_markup=card_keyboard(x.id))

@dp.callback_query(F.data.startswith("open:"))
async def open_card(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    with Session() as db:
        contact = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == c.from_user.id))
        rows = db.scalars(select(ChatMessage).where(ChatMessage.contact_id == cid).order_by(ChatMessage.created_at.desc()).limit(15)).all()
    if not contact:
        await c.message.answer("Карточка не найдена.")
        return
    set_active(c.from_user.id, cid)
    history = "\n".join(x.body for x in reversed(rows)) or "История пока пустая."
    await c.message.answer(f"Карточка: {contact.display_name}\nID: {cid}\nСтатус: {contact.status}\n\nПоследние сообщения:\n{history}\n\nТеперь новые пересланные сообщения и скриншоты будут сохраняться сюда.", reply_markup=card_keyboard(cid))

@dp.callback_query(F.data.startswith("analyze:"))
async def analyze_card(c: CallbackQuery):
    await c.answer("Запускаю анализ…")
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    source = get_contact_history(c.from_user.id, cid)
    if not source:
        await c.message.answer("В этой карточке пока нет сообщений.")
        return
    try:
        raw_result = await asyncio.to_thread(analyze_text, source)
        result, _, _ = split_analysis_result(raw_result)
        await send_long(c.message, result)
    except GeminiAPIError as exc:
        logging.exception("Gemini API callback request failed")
        await c.message.answer(f"Ошибка Gemini API: {exc}")
    except Exception as e:
        await c.message.answer(f"Ошибка анализа: {type(e).__name__}")

@dp.callback_query(F.data.startswith("invite_yes:"))
async def invite_yes(c: CallbackQuery):
    await c.answer("Согласие учтено.")
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    with Session() as db:
        contact = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == c.from_user.id))
        if not contact:
            return
        contact.meeting_offer_status = "accepted"
        db.add(Meeting(owner_id=c.from_user.id, contact_id=cid, description="Предложение встречи в антикинотеатре", status="planned"))
        db.commit()
    await c.message.answer("Согласие записано. Встреча добавлена в планируемые. После результата отметьте её в разделе «Встречи».")

@dp.callback_query(F.data.startswith("invite_no:"))
async def invite_no(c: CallbackQuery):
    await c.answer("Отказ учтён.")
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    with Session() as db:
        contact = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == c.from_user.id))
        if contact:
            contact.meeting_offer_status = "declined"
            db.commit()
    await c.message.answer("Отказ записан в карточку. Он учтён в общей статистике.")

@dp.callback_query(F.data.startswith("move:"))
async def move_card(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    with Session() as db:
        folders = db.scalars(select(Folder).where(Folder.owner_id == c.from_user.id)).all()
    rows = [[(f.name, f"setfolder:{cid}:{f.id}")] for f in folders]
    if rows:
        await c.message.answer("Выберите папку:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d)] for row in rows for t,d in row]))
    else:
        await c.message.answer("Сначала создайте папку кнопкой «Новая папка» внизу.")

@dp.callback_query(F.data.startswith("setfolder:"))
async def set_folder(c: CallbackQuery):
    await c.answer("Папка обновлена.")
    if not allowed(c.from_user.id):
        return
    _, cid, fid = c.data.split(":")
    with Session() as db:
        contact = db.scalar(select(Contact).where(Contact.id == int(cid), Contact.owner_id == c.from_user.id))
        folder = db.scalar(select(Folder).where(Folder.id == int(fid), Folder.owner_id == c.from_user.id))
        if contact and folder:
            contact.folder_id = folder.id
            db.commit()
    await c.message.answer("Карточка перемещена.")

@dp.callback_query(F.data.startswith("archive:"))
async def archive_card(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    cid = int(c.data.split(":")[1])
    with Session() as db:
        contact = db.scalar(select(Contact).where(Contact.id == cid, Contact.owner_id == c.from_user.id))
        if contact:
            contact.status = "archived"
            db.commit()
    if get_active(c.from_user.id) == cid:
        set_active(c.from_user.id, None)
    await c.message.answer("Карточка перемещена в архив. История сохранена.")

@dp.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    with Session() as db:
        contacts_count = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == c.from_user.id)) or 0
        messages_count = db.scalar(select(func.count(ChatMessage.id)).where(ChatMessage.owner_id == c.from_user.id)) or 0
        accepted = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == c.from_user.id, Contact.meeting_offer_status == "accepted")) or 0
        declined = db.scalar(select(func.count(Contact.id)).where(Contact.owner_id == c.from_user.id, Contact.meeting_offer_status == "declined")) or 0
        planned = db.scalar(select(func.count(Meeting.id)).where(Meeting.owner_id == c.from_user.id, Meeting.status == "planned")) or 0
        done = db.scalar(select(func.count(Meeting.id)).where(Meeting.owner_id == c.from_user.id, Meeting.status == "completed")) or 0
    total = accepted + declined
    rate = round(accepted * 100 / total, 1) if total else 0
    await c.message.answer(f"Статистика (фактические записи)\nКлиентов: {contacts_count}\nСообщений: {messages_count}\nСогласились на встречу: {accepted}\nОтказались: {declined}\nКонверсия предложения в согласие: {rate}%\nЗапланировано встреч: {planned}\nСостоялось встреч: {done}")

@dp.callback_query(F.data == "meetings")
async def meetings(c: CallbackQuery):
    await c.answer()
    if not allowed(c.from_user.id):
        return
    with Session() as db:
        rows = db.scalars(select(Meeting).where(Meeting.owner_id == c.from_user.id).order_by(Meeting.id.desc()).limit(30)).all()
    if not rows:
        await c.message.answer("Пока встреч нет.")
        return
    for x in rows:
        with Session() as db:
            contact = db.get(Contact, x.contact_id) if x.contact_id else None
        await c.message.answer(f"Встреча #{x.id} · {contact.display_name if contact else 'Клиент'}\nСтатус: {x.status}",
            reply_markup=kb([[("Состоялась", f"meeting_done:{x.id}"), ("Отменена", f"meeting_cancel:{x.id}"), ("Не пришёл", f"meeting_missed:{x.id}")]]))

@dp.callback_query(F.data.startswith("meeting_done:"))
@dp.callback_query(F.data.startswith("meeting_cancel:"))
@dp.callback_query(F.data.startswith("meeting_missed:"))
async def meeting_status(c: CallbackQuery):
    await c.answer("Статус сохранён.")
    if not allowed(c.from_user.id):
        return
    action, mid = c.data.split(":")
    status = {"meeting_done":"completed", "meeting_cancel":"cancelled", "meeting_missed":"no_show"}[action]
    with Session() as db:
        meeting = db.scalar(select(Meeting).where(Meeting.id == int(mid), Meeting.owner_id == c.from_user.id))
        if meeting:
            meeting.status = status
            db.commit()
    await c.message.answer("Результат встречи обновлён.")

@dp.callback_query(F.data == "help")
async def help_cb(c: CallbackQuery):
    await c.answer()
    if allowed(c.from_user.id):
        await c.message.answer("Создать карточку: /new Имя\nСоздать папку: /folder Название\nОткрыть карточку и добавлять туда пересланные сообщения/скриншоты. Анализ запускается кнопкой «Анализ ИИ». /menu — главное меню.")

@api.get("/health")
async def health():
    return {"status":"ok","service":"antik-ai-assistant"}

@api.on_event("startup")
async def configure_webhook():
    if DISABLE_TELEGRAM_WEBHOOK:
        logging.info("Telegram webhook disabled by configuration; health-only staging mode.")
        return
    base_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    if not base_url:
        raise RuntimeError("PUBLIC_BASE_URL is missing")
    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота и открыть клавиатуру"),
        BotCommand(command="menu", description="Показать главное меню"),
        BotCommand(command="new", description="Создать карточку клиента"),
        BotCommand(command="folder", description="Создать папку"),
    ])
    await bot.set_webhook(url=f"{base_url}/telegram/{WEBHOOK_SECRET}", secret_token=WEBHOOK_SECRET)

@api.on_event("shutdown")
async def shutdown_bot():
    if bot is not None:
        await bot.session.close()

background_updates: set[asyncio.Task] = set()

async def process_telegram_update(update: Update):
    try:
        await dp.feed_update(bot, update)
    except Exception:
        logging.exception("Telegram update processing failed; update_id=%s", update.update_id)

@api.post("/telegram/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if DISABLE_TELEGRAM_WEBHOOK or bot is None:
        raise HTTPException(status_code=503, detail="Telegram webhook is disabled on this staging instance")
    if not hmac.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")
    payload = await request.json()
    update = Update.model_validate(payload, context={"bot":bot})

    # Telegram retries webhook updates when processing takes too long. Claim each
    # update_id in the database before acknowledging it, so retries never trigger
    # a second AI request or a second reply.
    with Session() as db:
        claimed = db.execute(
            sql_text("INSERT INTO processed_updates (update_id, created_at) VALUES (:update_id, :created_at) ON CONFLICT (update_id) DO NOTHING"),
            {"update_id": update.update_id, "created_at": datetime.now(timezone.utc)},
        )
        db.commit()
        if claimed.rowcount == 0:
            logging.info("Ignoring duplicate Telegram update_id=%s", update.update_id)
            return {"ok": True, "duplicate": True}

    task = asyncio.create_task(process_telegram_update(update))
    background_updates.add(task)
    task.add_done_callback(background_updates.discard)
    return {"ok": True}
