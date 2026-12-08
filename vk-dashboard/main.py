import os, re
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

app = FastAPI(title="VK Public Community Monitor", version="0.1.0")
app.mount("/static", StaticFiles(directory="static"), name="static")
VK_API = "https://api.vk.com/method"
VK_VERSION = "5.199"
VK_TOKEN = os.getenv("VK_ACCESS_TOKEN", "").strip()

class ScanRequest(BaseModel):
    group_id: int
    count: int = 50
    keywords: list[str] = []

def clean(value, limit=500):
    return re.sub(r"\\s+", " ", value or "").strip()[:limit]

async def vk_call(method, params):
    if not VK_TOKEN:
        raise HTTPException(503, "VK_ACCESS_TOKEN is not configured. Add a VK API token in hosting environment.")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(VK_API + "/" + method, params={**params, "access_token": VK_TOKEN, "v": VK_VERSION})
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "VK API connection error: " + type(exc).__name__)
    if "error" in data:
        err = data["error"]
        raise HTTPException(502, "VK API error " + str(err.get("error_code")) + ": " + clean(err.get("error_msg", "Unknown error"), 180))
    return data.get("response", {})

@app.get("/", response_class=HTMLResponse)
async def home():
    with open("static/index.html", encoding="utf-8") as f:
        return f.read()

@app.get("/api/status")
async def status():
    return {"ok": True, "vk_token_configured": bool(VK_TOKEN), "mode": "public-community-monitor", "version": "0.1.0"}

@app.get("/api/search-groups")
async def search_groups(q: str = Query(min_length=2, max_length=80), count: int = 20):
    result = await vk_call("groups.search", {"q": q, "count": max(1, min(count, 50)), "type": "group,page,event"})
    return {"items": [{
        "id": x.get("id"), "name": clean(x.get("name", ""), 120),
        "screen_name": clean(x.get("screen_name", ""), 100),
        "members_count": x.get("members_count"), "is_closed": x.get("is_closed"),
        "type": x.get("type"),
        "url": ("https://vk.com/" + x["screen_name"]) if x.get("screen_name") else ("https://vk.com/club" + str(x.get("id")))
    } for x in result.get("items", [])]}

@app.post("/api/scan")
async def scan(req: ScanRequest):
    result = await vk_call("wall.get", {"owner_id": -abs(req.group_id), "count": max(1, min(req.count, 100)), "filter": "owner"})
    terms = [clean(k, 50).lower() for k in req.keywords if clean(k, 50)]
    posts = []
    for p in result.get("items", []):
        body = clean(p.get("text", ""), 3000)
        posts.append({
            "id": p.get("id"), "group_id": req.group_id, "date": p.get("date"), "text": body,
            "likes": (p.get("likes") or {}).get("count", 0),
            "comments": (p.get("comments") or {}).get("count", 0),
            "reposts": (p.get("reposts") or {}).get("count", 0),
            "views": (p.get("views") or {}).get("count"),
            "matches": [k for k in terms if k in body.lower()],
            "url": "https://vk.com/wall" + str(-abs(req.group_id)) + "_" + str(p.get("id"))
        })
    posts.sort(key=lambda x: (len(x["matches"]), x["comments"] + x["likes"] + x["reposts"]), reverse=True)
    return {"items": posts, "count": len(posts)}

@app.get("/health")
async def health():
    return {"status": "healthy"}
