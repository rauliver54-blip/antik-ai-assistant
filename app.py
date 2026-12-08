import asyncio
import os
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, Update
from fastapi import FastAPI, Request, HTTPException
import hashlib
import hmac
from dotenv import load_dotenv
from openai import OpenAI
from sqlalchemy import create_engine, String, Text, DateTime, ForeignKey, Integer, BigInteger, select, text as sql_text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./antik_assistant.db")
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or 0)
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is required")
if ADMIN_ID <= 0:
    raise RuntimeError("Set ADMIN_TELEGRAM_ID to your numeric Telegram user ID")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://") and "+psycopg" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
Session = sessionmaker(engine, expire_on_commit=False)

class Base(DeclarativeBase):
    pass

class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    display_name: Mapped[str] = mapped_column(String(160), default="Новый диалог")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="contact", cascade="all, delete-orphan")

class ChatMessage(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    direction: Mapped[str] = mapped_column(String(16), default="incoming")
    body: Mapped[str] = mapped_column(Text)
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

Base.metadata.create_all(engine)
# Telegram user IDs exceed PostgreSQL's 32-bit INTEGER range.
if engine.dialect.name == "postgresql":
    with engine.begin() as conn:
        for table in ("contacts", "messages", "meetings"):
            conn.execute(sql_text(
                f"ALTER TABLE {table} ALTER COLUMN owner_id TYPE BIGINT USING owner_id::BIGINT"
            ))
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
api = FastAPI(title='Antik AI Assistant')
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()

def allowed(uid: int) -> bool:
    return uid == ADMIN_ID

def menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Диалоги", callback_data="contacts"), InlineKeyboardButton(text="AI-анализ", callback_data="analyze")],
        [InlineKeyboardButton(text="Встречи", callback_data="meetings"), InlineKeyboardButton(text="Статистика", callback_data="stats")],
        [InlineKeyboardButton(text="Рекомендации", callback_data="tips"), InlineKeyboardButton(text="Настройки и приватность", callback_data="privacy")],
        [InlineKeyboardButton(text="Помощь", callback_data="help")]
    ])

def inbox_id(uid: int) -> int:
    with Session() as db:
        c = db.scalar(select(Contact).where(Contact.owner_id == uid, Contact.display_name == "Входящие"))
        if c is None:
            c = Contact(owner_id=uid, display_name="Входящие")
            db.add(c); db.commit(); db.refresh(c)
        return c.id

def save_message(uid: int, body: str):
    cid = inbox_id(uid)
    with Session() as db:
        db.add(ChatMessage(owner_id=uid, contact_id=cid, body=body[:12000]))
        db.commit()

def analyze_text(text: str) -> str:
    if not OPENAI_API_KEY:
        return "AI не настроен: добавьте OPENAI_API_KEY в Render Environment."
    client = OpenAI(api_key=OPENAI_API_KEY)
    r = client.responses.create(
        model=MODEL,
        instructions=("Ты — помощник по уважительной и естественной переписке. Не выдумывай факты и не приписывай человеку чувства. "
                      "Отделяй факты от гипотез, отмечай неопределённость. Не предлагай манипуляции, давление или обман. "
                      "Ничего не отправляй автоматически: пользователь сам решает, копировать ли текст."),
        input=("Проанализируй фрагмент и ответь по-русски, конкретно, в разделах:\n"
               "1. Кратко о ситуации.\n2. Факты из текста.\n3. Гипотезы и уверенность.\n"
               "4. Рекомендуемый следующий шаг и почему.\n5. Готовый рекомендуемый ответ.\n"
               "6. Ещё два варианта: лёгкий и более прямой.\n"
               "7. Возможные сценарии следующего ответа собеседника (это не предсказание).\n"
               "8. Что ответить дальше для каждого сценария.\n9. Чего избегать.\n\nПереписка:\n" + text)
    )
    return r.output_text

@dp.message(CommandStart())
async def start(m: Message):
    if not allowed(m.from_user.id):
        await m.answer("Доступ закрыт.")
        return
    await m.answer("Antik AI Assistant. Передавайте только сообщения, которые вы вправе обрабатывать. "
                    "Бот не читает личные чаты автоматически и не отправляет ответы собеседникам.",
                    reply_markup=menu())

@dp.message(Command("menu"))
async def show_menu(m: Message):
    if allowed(m.from_user.id):
        await m.answer("Главное меню:", reply_markup=menu())

@dp.message(Command("new"))
async def new_contact(m: Message):
    if not allowed(m.from_user.id): return
    name = (m.text or "").partition(" ")[2].strip() or "Новый диалог"
    with Session() as db:
        c = Contact(owner_id=m.from_user.id, display_name=name[:160])
        db.add(c); db.commit(); db.refresh(c)
        await m.answer(f"Создана карточка #{c.id}: {c.display_name}")

@dp.message(Command("analyze_text"))
async def analyze_one(m: Message):
    if not allowed(m.from_user.id): return
    source = (m.text or "").partition(" ")[2].strip()
    if not source:
        await m.answer("Формат: /analyze_text текст переписки")
        return
    await m.answer("Анализирую…")
    try:
        result = await asyncio.to_thread(analyze_text, source)
        for i in range(0, len(result), 3900):
            await m.answer(result[i:i+3900])
    except Exception as e:
        await m.answer(f"Ошибка анализа: {type(e).__name__}")

@dp.message(Command("analyze"))
async def analyze_saved(m: Message):
    if not allowed(m.from_user.id): return
    with Session() as db:
        rows = db.scalars(select(ChatMessage).where(ChatMessage.owner_id == m.from_user.id)
                          .order_by(ChatMessage.created_at.desc()).limit(30)).all()
    source = "\n".join(x.body for x in reversed(rows))
    if not source:
        await m.answer("Нет сохранённых сообщений. Перешлите фрагмент или используйте /analyze_text.")
        return
    await m.answer("Анализирую сохранённые сообщения…")
    try:
        result = await asyncio.to_thread(analyze_text, source)
        for i in range(0, len(result), 3900):
            await m.answer(result[i:i+3900])
    except Exception as e:
        await m.answer(f"Ошибка анализа: {type(e).__name__}")

@dp.message(Command("meeting"))
async def add_meeting(m: Message):
    if not allowed(m.from_user.id): return
    desc = (m.text or "").partition(" ")[2].strip()
    if not desc:
        await m.answer("Формат: /meeting описание встречи")
        return
    with Session() as db:
        db.add(Meeting(owner_id=m.from_user.id, description=desc[:300])); db.commit()
    await m.answer("Встреча добавлена.")

@dp.message(Command("clear"))
async def clear(m: Message):
    if not allowed(m.from_user.id): return
    with Session() as db:
        db.query(ChatMessage).filter(ChatMessage.owner_id == m.from_user.id).delete()
        db.query(Contact).filter(Contact.owner_id == m.from_user.id).delete()
        db.query(Meeting).filter(Meeting.owner_id == m.from_user.id).delete()
        db.commit()
    await m.answer("Локальные карточки, сообщения и встречи удалены.")

@dp.message(F.forward_origin)
async def forwarded(m: Message):
    if not allowed(m.from_user.id): return
    body = m.text or m.caption or "[Пересланное сообщение без текста]"
    save_message(m.from_user.id, body)
    await m.answer("Сохранено во входящий поток. Для анализа используйте /analyze.")

@dp.message(F.text)
async def plain_text(m: Message):
    if not allowed(m.from_user.id) or (m.text or "").startswith("/"): return
    save_message(m.from_user.id, m.text)
    await m.answer("Сохранено. Для анализа используйте /analyze.")

@dp.callback_query(F.data == "contacts")
async def contacts(c: CallbackQuery):
    if not allowed(c.from_user.id): await c.answer("Доступ закрыт", show_alert=True); return
    with Session() as db:
        rows = db.scalars(select(Contact).where(Contact.owner_id == c.from_user.id).order_by(Contact.id.desc()).limit(25)).all()
    await c.message.answer("Диалоги:\n" + ("\n".join(f"#{x.id} — {x.display_name}" for x in rows) if rows else "Пока нет карточек. Создать: /new Имя"))
    await c.answer()

@dp.callback_query(F.data == "analyze")
async def analyze_btn(c: CallbackQuery):
    if not allowed(c.from_user.id): await c.answer("Доступ закрыт", show_alert=True); return
    await c.answer()
    await c.message.answer("Для анализа сохранённой истории: /analyze. Для отдельного фрагмента: /analyze_text текст.")

@dp.callback_query(F.data == "meetings")
async def meetings(c: CallbackQuery):
    if not allowed(c.from_user.id): await c.answer("Доступ закрыт", show_alert=True); return
    with Session() as db:
        rows = db.scalars(select(Meeting).where(Meeting.owner_id == c.from_user.id).order_by(Meeting.id.desc()).limit(20)).all()
    await c.message.answer("Встречи:\n" + ("\n".join(f"#{x.id} — {x.description} [{x.status}]" for x in rows) if rows else "Пока нет. Добавить: /meeting описание"))
    await c.answer()

@dp.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    if not allowed(c.from_user.id): await c.answer("Доступ закрыт", show_alert=True); return
    with Session() as db:
        a = len(db.scalars(select(Contact).where(Contact.owner_id == c.from_user.id)).all())
        b = len(db.scalars(select(ChatMessage).where(ChatMessage.owner_id == c.from_user.id)).all())
        d = len(db.scalars(select(Meeting).where(Meeting.owner_id == c.from_user.id)).all())
    await c.message.answer(f"Сохранённые данные:\nКарточек: {a}\nСообщений: {b}\nВстреч: {d}\nЭто фактические счётчики, не прогноз.")
    await c.answer()

@dp.callback_query(F.data == "tips")
async def tips(c: CallbackQuery):
    if allowed(c.from_user.id):
        await c.message.answer("Рекомендации формируются после анализа. Факты и предположения разделяются.")
    await c.answer()

@dp.callback_query(F.data == "privacy")
async def privacy(c: CallbackQuery):
    if allowed(c.from_user.id):
        await c.message.answer("Бот обрабатывает только переданные ему данные. Не отправляйте пароли, коды, платёжные данные и лишнюю личную информацию. /clear удаляет записи из рабочей БД. Передавайте сообщения третьих лиц внешнему AI только при наличии надлежащего основания.")
    await c.answer()

@dp.callback_query(F.data == "help")
async def help_cb(c: CallbackQuery):
    if allowed(c.from_user.id):
        await c.message.answer("/menu — меню\n/new Имя — карточка\n/analyze — анализ сохранённого\n/analyze_text текст — анализ фрагмента\n/meeting описание — встреча\n/clear — удалить локальные данные")
    await c.answer()

@api.get('/health')
async def health():
    return {'status': 'ok', 'service': 'antik-ai-assistant'}

@api.on_event('startup')
async def configure_webhook():
    base_url = os.getenv('RENDER_EXTERNAL_URL', '').rstrip('/')
    if not base_url:
        raise RuntimeError('RENDER_EXTERNAL_URL is missing')
    await bot.set_webhook(url=f'{base_url}/telegram/{WEBHOOK_SECRET}', secret_token=WEBHOOK_SECRET)

@api.on_event('shutdown')
async def shutdown_bot():
    await bot.session.close()

@api.post('/telegram/{secret}')
async def telegram_webhook(secret: str, request: Request):
    if not hmac.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail='Forbidden')
    payload = await request.json()
    update = Update.model_validate(payload, context={'bot': bot})
    await dp.feed_update(bot, update)
    return {'ok': True}
