from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(os.getenv("DATABASE_PATH", str(DATA_DIR / "nexa_ai.sqlite3")))
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ALLOW_LOCAL_DEMO = os.getenv("ALLOW_LOCAL_DEMO", "false").strip().lower() in {"1", "true", "yes"}
HOSTED_DOMAIN = os.getenv("DOMAIN", "").strip() or "bot-1784633652-7413-ososs.bothost.tech"
HOSTED_DOMAIN = HOSTED_DOMAIN.removeprefix("https://").removeprefix("http://").strip("/")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip() or f"https://{HOSTED_DOMAIN}"
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "3000"))
MAX_FILE_BYTES = int(os.getenv("MAX_FILE_MB", "8")) * 1024 * 1024
MAX_TOTAL_UPLOAD_BYTES = int(os.getenv("MAX_TOTAL_UPLOAD_MB", "20")) * 1024 * 1024
MAX_HISTORY_MESSAGES = 24

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("nexa-ai")


def load_fernet() -> Fernet:
    secret = os.getenv("APP_SECRET", "").strip()
    if secret:
        try:
            return Fernet(secret.encode())
        except Exception as exc:
            raise RuntimeError("APP_SECRET должен быть корректным ключом Fernet. Создайте его командой: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"") from exc
    secret_file = DATA_DIR / ".app_secret"
    if secret_file.exists():
        return Fernet(secret_file.read_bytes().strip())
    key = Fernet.generate_key()
    secret_file.write_bytes(key)
    try:
        secret_file.chmod(0o600)
    except OSError:
        pass
    log.warning("Создан .app_secret. Не удаляйте его и не публикуйте: он нужен для расшифровки API-ключей.")
    return Fernet(key)


cipher = load_fernet()

PROVIDERS: dict[str, dict[str, str]] = {
    "openai": {"title": "OpenAI", "base": "https://api.openai.com/v1", "default_model": "gpt-4.1-mini", "kind": "openai"},
    "anthropic": {"title": "Anthropic", "base": "https://api.anthropic.com", "default_model": "claude-sonnet-4-5", "kind": "anthropic"},
    "gemini": {"title": "Google Gemini", "base": "https://generativelanguage.googleapis.com/v1beta", "default_model": "gemini-2.5-flash", "kind": "gemini"},
    "openrouter": {"title": "OpenRouter", "base": "https://openrouter.ai/api/v1", "default_model": "openai/gpt-4.1-mini", "kind": "openai"},
    "custom": {"title": "Свой API / шлюз", "base": "https://gapi.basisweb.ru/v1", "default_model": "gpt-6.2-astra", "kind": "openai"},
}


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS provider_configs (
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            api_key_enc BLOB NOT NULL,
            base_url TEXT NOT NULL,
            model TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY(user_id, provider)
        );
        CREATE TABLE IF NOT EXISTS preferences (
            user_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            model TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chats (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            title TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS usage_totals (
            user_id TEXT PRIMARY KEY,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            requests INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS agent_tasks (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            status TEXT NOT NULL,
            result TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """)
        # Migrate usage accounting without deleting existing counters.
        usage_columns = {row[1] for row in con.execute("PRAGMA table_info(usage_totals)").fetchall()}
        if "reported_cost_usd" not in usage_columns:
            con.execute("ALTER TABLE usage_totals ADD COLUMN reported_cost_usd REAL NOT NULL DEFAULT 0")
        if "unpriced_requests" not in usage_columns:
            con.execute("ALTER TABLE usage_totals ADD COLUMN unpriced_requests INTEGER NOT NULL DEFAULT 0")
        if "estimated_cost" not in usage_columns:
            con.execute("ALTER TABLE usage_totals ADD COLUMN estimated_cost REAL NOT NULL DEFAULT 0")
        if "estimated_requests" not in usage_columns:
            con.execute("ALTER TABLE usage_totals ADD COLUMN estimated_requests INTEGER NOT NULL DEFAULT 0")
        con.execute("""CREATE TABLE IF NOT EXISTS model_prices (
            user_id TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
            input_per_token REAL NOT NULL, output_per_token REAL NOT NULL, updated_at INTEGER NOT NULL,
            PRIMARY KEY(user_id,provider,model)
        )""")
        # If the server restarted mid-task, make the job available to the worker again.
        con.execute("UPDATE agent_tasks SET status='queued' WHERE status='running'")


class ConfigIn(BaseModel):
    provider: str
    api_key: str = ""
    model: str = ""
    base_url: str = ""


class SelectIn(BaseModel):
    provider: str
    model: str


class AttachmentIn(BaseModel):
    name: str
    mime: str = "application/octet-stream"
    data: str


class ChatIn(BaseModel):
    chat_id: str | None = None
    message: str = Field(min_length=1, max_length=30000)
    provider: str
    model: str = Field(min_length=1, max_length=200)
    attachments: list[AttachmentIn] = Field(default_factory=list)


class TaskIn(BaseModel):
    prompt: str = Field(min_length=5, max_length=10000)
    provider: str
    model: str = Field(min_length=1, max_length=200)


class DeleteConfigIn(BaseModel):
    provider: str


def telegram_user_from_init_data(init_data: str) -> str:
    if not BOT_TOKEN:
        raise HTTPException(401, "Бот не настроен. Для локального теста оставьте BOT_TOKEN пустым.")
    if not init_data:
        raise HTTPException(401, "Откройте приложение через Telegram-бота.")
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        parsed.pop("signature", None)
        auth_date = int(parsed.get("auth_date", "0"))
        if not received_hash or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            raise ValueError("stale")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("hash")
        user = json.loads(parsed.get("user", "{}"))
        user_id = str(user.get("id", ""))
        if not user_id:
            raise ValueError("no user")
        return user_id
    except Exception as exc:
        raise HTTPException(401, "Не удалось подтвердить сессию Telegram. Закройте Mini App и откройте снова.") from exc


async def get_user(request: Request) -> str:
    # Validate Telegram initData when the Mini App supplies it.
    init_data = request.headers.get("x-telegram-init-data", "").strip()
    if init_data:
        return telegram_user_from_init_data(init_data)
    # Otherwise use the encrypted anonymous browser session assigned by middleware.
    browser_user_id = getattr(request.state, "browser_user_id", "")
    if browser_user_id:
        return browser_user_id
    raise HTTPException(401, "Не удалось создать браузерную сессию. Разрешите cookies и обновите страницу.")


def get_config(user_id: str, provider: str) -> dict[str, str] | None:
    with db() as con:
        row = con.execute("SELECT * FROM provider_configs WHERE user_id=? AND provider=?", (user_id, provider)).fetchone()
    if not row:
        return None
    try:
        api_key = cipher.decrypt(row["api_key_enc"]).decode()
    except InvalidToken as exc:
        raise HTTPException(500, "Не удалось расшифровать ключ. Проверьте APP_SECRET/.app_secret.") from exc
    return {"api_key": api_key, "base_url": row["base_url"], "model": row["model"]}


def choose_provider_base(provider: str, custom: str) -> str:
    if provider not in PROVIDERS:
        raise HTTPException(400, "Неизвестный провайдер")
    base = custom.strip() or PROVIDERS[provider]["base"]
    if provider == "custom" and not base:
        raise HTTPException(400, "Укажите Base URL вашего API-шлюза. Адрес нельзя безопасно угадать.")
    if not base.startswith("https://"):
        raise HTTPException(400, "API URL должен начинаться с https://")
    if "?" in base or "#" in base:
        raise HTTPException(400, "В Base URL не должно быть query-параметров или #fragment.")
    return base.rstrip("/")


async def provider_models(provider: str, cfg: dict[str, str]) -> list[dict[str, str]]:
    key = cfg["api_key"]
    base = cfg["base_url"]
    timeout = httpx.Timeout(20.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, trust_env=True) as client:
        if provider in ("openai", "openrouter", "custom"):
            url = f"{base}/models"
            # OpenRouter can expose text, image, audio and other modality catalogs.
            if provider == "openrouter":
                url += "?output_modalities=all&limit=1000"
            response = await client.get(url, headers={"Authorization": f"Bearer {key}"})
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("data", [])
            return [{"id": str(x.get("id", "")), "name": str(x.get("name") or x.get("id", "")), "context_length": x.get("context_length"), "architecture": x.get("architecture", {}), "pricing": x.get("pricing", {})} for x in rows if x.get("id")][:1000]
        if provider == "anthropic":
            response = await client.get(f"{base}/v1/models?limit=100", headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            response.raise_for_status()
            payload = response.json()
            return [{"id": x.get("id", ""), "name": x.get("display_name") or x.get("id", "")} for x in payload.get("data", []) if x.get("id")]
        if provider == "gemini":
            response = await client.get(f"{base}/models", headers={"x-goog-api-key": key})
            response.raise_for_status()
            payload = response.json()
            out = []
            for x in payload.get("models", []):
                methods = x.get("supportedGenerationMethods", [])
                name = x.get("name", "").replace("models/", "", 1)
                if name and (not methods or "generateContent" in methods):
                    out.append({"id": name, "name": x.get("displayName") or name})
            return out[:300]
    return []


def extract_attachment(att: AttachmentIn) -> tuple[str | None, dict[str, str] | None]:
    """Returns extracted text and optional image data for provider-native vision input."""
    name = Path(att.name).name[:180]
    try:
        raw = base64.b64decode(att.data, validate=True)
    except Exception as exc:
        raise HTTPException(400, f"Файл {name}: некорректные данные") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(413, f"Файл {name} больше лимита {MAX_FILE_BYTES // (1024*1024)} МБ")
    mime = att.mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mime.startswith("image/"):
        if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
            raise HTTPException(400, f"Формат изображения {mime} пока не поддерживается")
        return None, {"name": name, "mime": mime, "data": base64.b64encode(raw).decode()}
    suffix = Path(name).suffix.lower()
    text: str
    try:
        if suffix in {".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".py", ".js", ".ts", ".css", ".sql", ".yaml", ".yml", ".log", ".ini", ".toml", ".sh", ".java", ".go", ".rs", ".c", ".cpp", ".h"}:
            text = raw.decode("utf-8-sig", errors="replace")
        elif suffix == ".pdf":
            from pypdf import PdfReader
            import io
            reader = PdfReader(io.BytesIO(raw))
            text = "\n\n".join(page.extract_text() or "" for page in reader.pages[:80])
        elif suffix == ".docx":
            from docx import Document
            import io
            doc = Document(io.BytesIO(raw))
            text = "\n".join(p.text for p in doc.paragraphs)
        elif suffix == ".xlsx":
            from openpyxl import load_workbook
            import io
            workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            chunks = []
            for sheet in workbook.worksheets[:10]:
                chunks.append(f"[Лист: {sheet.title}]")
                for row in sheet.iter_rows(max_row=300, values_only=True):
                    chunks.append("\t".join("" if v is None else str(v) for v in row))
            text = "\n".join(chunks)
        elif suffix == ".pptx":
            from pptx import Presentation
            import io
            prs = Presentation(io.BytesIO(raw))
            chunks = []
            for i, slide in enumerate(prs.slides[:80], 1):
                chunks.append(f"[Слайд {i}]")
                chunks.extend(shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False))
            text = "\n".join(chunks)
        else:
            raise HTTPException(400, f"Формат {suffix or mime} пока не поддерживается. Прикрепите PDF, DOCX, XLSX, PPTX или текстовый файл.")
    except HTTPException:
        raise
    except ImportError as exc:
        raise HTTPException(400, f"Для чтения {suffix} не установлен модуль. Переустановите requirements.txt.") from exc
    except Exception as exc:
        raise HTTPException(400, f"Не удалось прочитать файл {name}: {str(exc)[:180]}") from exc
    return f"\n\n--- Файл: {name} ---\n{text[:120000]}", None


async def call_openai_compatible(cfg: dict[str, str], model: str, history: list[dict[str, Any]], user_text: str, images: list[dict[str, str]]) -> tuple[str, dict[str, int]]:
    base = cfg["base_url"].rstrip("/")
    messages: list[dict[str, Any]] = [{"role": "system", "content": "Ты полезный ИИ-ассистент. Отвечай на языке пользователя. Если приложены файлы, анализируй их содержимое."}]
    for item in history[-MAX_HISTORY_MESSAGES:]:
        if item["role"] in ("user", "assistant"):
            messages.append({"role": item["role"], "content": item["content"]})
    parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    for image in images:
        parts.append({"type": "image_url", "image_url": {"url": f"data:{image['mime']};base64,{image['data']}"}})
    messages.append({"role": "user", "content": parts if images else user_text})
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), trust_env=True) as client:
        r = await client.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}, json={"model": model, "messages": messages, "max_tokens": 4096})
        if r.is_error:
            raise RuntimeError(f"API вернул {r.status_code}: {r.text[:700]}")
        payload = r.json()
    answer = payload.get("choices", [{}])[0].get("message", {}).get("content", "")
    if isinstance(answer, list):
        answer = "\n".join(str(x.get("text", "")) for x in answer if isinstance(x, dict))
    usage = payload.get("usage", {}) or {}
    result_usage = {"input": int(usage.get("prompt_tokens", 0)), "output": int(usage.get("completion_tokens", 0))}
    reported_cost = usage.get("cost", payload.get("cost"))
    if reported_cost is not None:
        try:
            result_usage["cost"] = float(reported_cost)
        except (TypeError, ValueError):
            pass
    return str(answer or "Модель вернула пустой ответ."), result_usage


async def call_anthropic(cfg: dict[str, str], model: str, history: list[dict[str, Any]], user_text: str, images: list[dict[str, str]]) -> tuple[str, dict[str, int]]:
    messages: list[dict[str, Any]] = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        if item["role"] in ("user", "assistant"):
            messages.append({"role": item["role"], "content": item["content"]})
    content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    for image in images:
        content.append({"type": "image", "source": {"type": "base64", "media_type": image["mime"], "data": image["data"]}})
    messages.append({"role": "user", "content": content if images else user_text})
    base = cfg["base_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), trust_env=True) as client:
        r = await client.post(f"{base}/v1/messages", headers={"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01", "Content-Type": "application/json"}, json={"model": model, "max_tokens": 4096, "system": "Ты полезный ИИ-ассистент. Отвечай на языке пользователя. Анализируй приложенные файлы.", "messages": messages})
        if r.is_error:
            raise RuntimeError(f"Anthropic API вернул {r.status_code}: {r.text[:700]}")
        payload = r.json()
    answer = "\n".join(x.get("text", "") for x in payload.get("content", []) if x.get("type") == "text")
    usage = payload.get("usage", {}) or {}
    return answer or "Модель вернула пустой ответ.", {"input": int(usage.get("input_tokens", 0)), "output": int(usage.get("output_tokens", 0))}


async def call_gemini(cfg: dict[str, str], model: str, history: list[dict[str, Any]], user_text: str, images: list[dict[str, str]]) -> tuple[str, dict[str, int]]:
    contents: list[dict[str, Any]] = []
    for item in history[-MAX_HISTORY_MESSAGES:]:
        if item["role"] in ("user", "assistant"):
            contents.append({"role": "model" if item["role"] == "assistant" else "user", "parts": [{"text": item["content"]}]})
    parts: list[dict[str, Any]] = [{"text": user_text}]
    for image in images:
        parts.append({"inline_data": {"mime_type": image["mime"], "data": image["data"]}})
    contents.append({"role": "user", "parts": parts})
    base = cfg["base_url"].rstrip("/")
    url = f"{base}/models/{model}:generateContent"
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20), trust_env=True) as client:
        r = await client.post(url, headers={"x-goog-api-key": cfg["api_key"], "Content-Type": "application/json"}, json={"systemInstruction": {"parts": [{"text": "Ты полезный ИИ-ассистент. Отвечай на языке пользователя и анализируй приложенные файлы."}]}, "contents": contents, "generationConfig": {"maxOutputTokens": 4096}})
        if r.is_error:
            raise RuntimeError(f"Gemini API вернул {r.status_code}: {r.text[:700]}")
        payload = r.json()
    answer = "\n".join(p.get("text", "") for p in payload.get("candidates", [{}])[0].get("content", {}).get("parts", []) if p.get("text"))
    usage = payload.get("usageMetadata", {}) or {}
    return answer or "Модель вернула пустой ответ.", {"input": int(usage.get("promptTokenCount", 0)), "output": int(usage.get("candidatesTokenCount", 0))}


async def ask_model(provider: str, model: str, cfg: dict[str, str], history: list[dict[str, Any]], message: str, images: list[dict[str, str]] | None = None) -> tuple[str, dict[str, int]]:
    images = images or []
    kind = PROVIDERS.get(provider, {}).get("kind")
    if kind == "anthropic":
        return await call_anthropic(cfg, model, history, message, images)
    if kind == "gemini":
        return await call_gemini(cfg, model, history, message, images)
    return await call_openai_compatible(cfg, model, history, message, images)


def add_usage(user_id: str, usage: dict[str, Any], provider: str = "", model: str = "") -> dict[str, Any]:
    reported_cost = usage.get("cost")
    known_cost = reported_cost is not None
    estimated_cost = 0.0
    estimated = False
    try:
        reported_cost = max(0.0, float(reported_cost)) if known_cost else 0.0
    except (TypeError, ValueError):
        reported_cost = 0.0
        known_cost = False
    with db() as con:
        if not known_cost and provider and model:
            price = con.execute(
                "SELECT input_per_token,output_per_token FROM model_prices WHERE user_id=? AND provider=? AND model=?",
                (user_id, provider, model)
            ).fetchone()
            if price:
                estimated_cost = max(0.0, float(usage.get("input", 0)) * price["input_per_token"] +
                                     float(usage.get("output", 0)) * price["output_per_token"])
                estimated = True
        con.execute("""INSERT INTO usage_totals(user_id,input_tokens,output_tokens,requests,reported_cost_usd,unpriced_requests,estimated_cost,estimated_requests)
        VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET
          input_tokens=input_tokens+excluded.input_tokens,
          output_tokens=output_tokens+excluded.output_tokens,
          requests=requests+1,
          reported_cost_usd=reported_cost_usd+excluded.reported_cost_usd,
          unpriced_requests=unpriced_requests+excluded.unpriced_requests,
          estimated_cost=estimated_cost+excluded.estimated_cost,
          estimated_requests=estimated_requests+excluded.estimated_requests""",
        (user_id, usage.get("input", 0), usage.get("output", 0), 1, reported_cost,
         0 if (known_cost or estimated) else 1, estimated_cost, 1 if estimated else 0))
    return {"cost": reported_cost if known_cost else estimated_cost if estimated else None,
            "source": "provider" if known_cost else "catalog_estimate" if estimated else "unavailable"}


def ensure_config(user_id: str, provider: str) -> dict[str, str]:
    if provider not in PROVIDERS:
        raise HTTPException(400, "Неизвестный провайдер")
    cfg = get_config(user_id, provider)
    if not cfg:
        raise HTTPException(400, f"Сначала добавьте API-ключ для {PROVIDERS[provider]['title']} в настройках")
    return cfg


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    worker = asyncio.create_task(task_worker())
    yield
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass


app = FastAPI(title="NEXA AI", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def browser_session_middleware(request: Request, call_next):
    # Telegram users keep cryptographic initData authentication.
    # Plain browsers / WebViews get their own encrypted anonymous session.
    set_cookie = False
    if not request.headers.get("x-telegram-init-data", "").strip():
        cookie_value = request.cookies.get("nexa_browser_session", "")
        browser_user_id = ""
        if cookie_value:
            try:
                browser_user_id = cipher.decrypt(cookie_value.encode(), ttl=60 * 60 * 24 * 365).decode()
            except (InvalidToken, ValueError, UnicodeDecodeError):
                browser_user_id = ""
        if not browser_user_id:
            browser_user_id = "browser:" + secrets.token_urlsafe(24)
            set_cookie = True
        request.state.browser_user_id = browser_user_id
    response = await call_next(request)
    if set_cookie:
        encrypted = cipher.encrypt(request.state.browser_user_id.encode()).decode()
        response.set_cookie(
            "nexa_browser_session", encrypted,
            max_age=60 * 60 * 24 * 365,
            httponly=True, secure=True, samesite="none", path="/",
        )
    return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/health")
async def health():
    return {"ok": True, "bot_configured": bool(BOT_TOKEN), "version": "1.1.0"}


@app.get("/api/config")
async def api_config(request: Request, user_id: str = ""):
    uid = await get_user(request)
    with db() as con:
        rows = con.execute("SELECT provider,base_url,model FROM provider_configs WHERE user_id=?", (uid,)).fetchall()
        pref = con.execute("SELECT provider,model FROM preferences WHERE user_id=?", (uid,)).fetchone()
        usage = con.execute("SELECT input_tokens,output_tokens,requests,reported_cost_usd,estimated_cost,estimated_requests,unpriced_requests FROM usage_totals WHERE user_id=?", (uid,)).fetchone()
    configs = {r["provider"]: {"connected": True, "base_url": r["base_url"], "model": r["model"]} for r in rows}
    if pref:
        selected = {"provider": pref["provider"], "model": pref["model"]}
    else:
        selected = {"provider": "openai", "model": PROVIDERS["openai"]["default_model"]}
    return {"providers": PROVIDERS, "configs": configs, "selected": selected, "usage": dict(usage) if usage else {"input_tokens": 0, "output_tokens": 0, "requests": 0}, "auth_mode": "telegram+browser" if BOT_TOKEN else "browser"}


@app.post("/api/config")
async def save_config(body: ConfigIn, request: Request):
    uid = await get_user(request)
    if body.provider not in PROVIDERS:
        raise HTTPException(400, "Неизвестный провайдер")
    old = get_config(uid, body.provider)
    key = body.api_key.strip() or (old["api_key"] if old else "")
    if not key:
        raise HTTPException(400, "Вставьте API-ключ")
    base = choose_provider_base(body.provider, body.base_url or (old["base_url"] if old else ""))
    model = body.model.strip() or (old["model"] if old else PROVIDERS[body.provider]["default_model"])
    if not model:
        raise HTTPException(400, "Укажите ID модели")
    encrypted = cipher.encrypt(key.encode())
    with db() as con:
        con.execute("""INSERT INTO provider_configs(user_id,provider,api_key_enc,base_url,model,updated_at) VALUES(?,?,?,?,?,?)
        ON CONFLICT(user_id,provider) DO UPDATE SET api_key_enc=excluded.api_key_enc,base_url=excluded.base_url,model=excluded.model,updated_at=excluded.updated_at""",
        (uid, body.provider, encrypted, base, model, int(time.time())))
        con.execute("INSERT INTO preferences(user_id,provider,model) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider,model=excluded.model", (uid, body.provider, model))
    return {"ok": True, "provider": body.provider, "model": model, "connected": True}


@app.post("/api/config/select")
async def select_config(body: SelectIn, request: Request):
    uid = await get_user(request)
    ensure_config(uid, body.provider)
    with db() as con:
        con.execute("UPDATE provider_configs SET model=? WHERE user_id=? AND provider=?", (body.model, uid, body.provider))
        con.execute("INSERT INTO preferences(user_id,provider,model) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider,model=excluded.model", (uid, body.provider, body.model))
    return {"ok": True}


@app.delete("/api/config")
async def delete_config(request: Request, provider: str):
    uid = await get_user(request)
    with db() as con:
        con.execute("DELETE FROM provider_configs WHERE user_id=? AND provider=?", (uid, provider))
        pref = con.execute("SELECT provider,model FROM provider_configs WHERE user_id=? ORDER BY updated_at DESC LIMIT 1", (uid,)).fetchone()
        if pref:
            con.execute("INSERT INTO preferences(user_id,provider,model) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET provider=excluded.provider,model=excluded.model", (uid, pref["provider"], pref["model"]))
    return {"ok": True}


@app.get("/api/models")
async def api_models(request: Request, provider: str):
    uid = await get_user(request)
    cfg = ensure_config(uid, provider)
    try:
        models = await provider_models(provider, cfg)
        # Cache per-token pricing supplied by the gateway's model catalogue.
        with db() as con:
            for item in models:
                pricing = item.get("pricing") or {}
                try:
                    input_price = float(pricing["prompt"])
                    output_price = float(pricing["completion"])
                    if input_price >= 0 and output_price >= 0:
                        con.execute("""INSERT INTO model_prices(user_id,provider,model,input_per_token,output_per_token,updated_at)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,provider,model) DO UPDATE SET
                        input_per_token=excluded.input_per_token,output_per_token=excluded.output_per_token,updated_at=excluded.updated_at""",
                        (uid, provider, item["id"], input_price, output_price, int(time.time())))
                except (KeyError, TypeError, ValueError):
                    continue
        return {"models": models, "source": "provider"}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, f"Не удалось получить список моделей: {exc.response.text[:500]}") from exc
    except Exception as exc:
        raise HTTPException(502, f"Не удалось загрузить список моделей: {str(exc)[:300]}") from exc


def create_chat(user_id: str, title: str) -> str:
    chat_id = str(uuid.uuid4())
    now = int(time.time())
    with db() as con:
        con.execute("INSERT INTO chats(id,user_id,title,created_at,updated_at) VALUES(?,?,?,?,?)", (chat_id, user_id, title[:70], now, now))
    return chat_id


@app.get("/api/chats")
async def list_chats(request: Request):
    uid = await get_user(request)
    with db() as con:
        rows = con.execute("SELECT id,title,created_at,updated_at FROM chats WHERE user_id=? ORDER BY updated_at DESC LIMIT 80", (uid,)).fetchall()
    return {"chats": [dict(r) for r in rows]}


@app.get("/api/chats/{chat_id}")
async def get_chat(chat_id: str, request: Request):
    uid = await get_user(request)
    with db() as con:
        chat = con.execute("SELECT id,title FROM chats WHERE id=? AND user_id=?", (chat_id, uid)).fetchone()
        if not chat:
            raise HTTPException(404, "Чат не найден")
        rows = con.execute("SELECT role,content,created_at FROM messages WHERE chat_id=? AND user_id=? ORDER BY id", (chat_id, uid)).fetchall()
    return {"chat": dict(chat), "messages": [dict(r) for r in rows]}


@app.delete("/api/chats/{chat_id}")
async def delete_chat(chat_id: str, request: Request):
    uid = await get_user(request)
    with db() as con:
        con.execute("DELETE FROM chats WHERE id=? AND user_id=?", (chat_id, uid))
    return {"ok": True}


@app.post("/api/chat")
async def chat(body: ChatIn, request: Request):
    uid = await get_user(request)
    cfg = ensure_config(uid, body.provider)
    cfg["model"] = body.model
    if len(body.attachments) > 8:
        raise HTTPException(413, "Можно прикрепить не более 8 файлов за раз")
    total = sum(len(x.data) * 3 // 4 for x in body.attachments)
    if total > MAX_TOTAL_UPLOAD_BYTES:
        raise HTTPException(413, "Суммарный размер вложений слишком большой")
    text_chunks: list[str] = []
    images: list[dict[str, str]] = []
    file_names: list[str] = []
    for item in body.attachments:
        text, image_data = extract_attachment(item)
        file_names.append(Path(item.name).name)
        if text:
            text_chunks.append(text)
        if image_data:
            images.append(image_data)
    prompt = body.message + ("\n\n" + "\n".join(text_chunks) if text_chunks else "")
    chat_id = body.chat_id or create_chat(uid, body.message[:55])
    with db() as con:
        chat_row = con.execute("SELECT id FROM chats WHERE id=? AND user_id=?", (chat_id, uid)).fetchone()
        if not chat_row:
            raise HTTPException(404, "Чат не найден")
        history_rows = con.execute("SELECT role,content FROM messages WHERE chat_id=? AND user_id=? ORDER BY id DESC LIMIT ?", (chat_id, uid, MAX_HISTORY_MESSAGES)).fetchall()
        history = [dict(x) for x in reversed(history_rows)]
        con.execute("INSERT INTO messages(chat_id,user_id,role,content,created_at) VALUES(?,?,?,?,?)", (chat_id, uid, "user", body.message + ("\n\n📎 " + ", ".join(file_names) if file_names else ""), int(time.time())))
        con.execute("UPDATE chats SET updated_at=? WHERE id=?", (int(time.time()), chat_id))
    try:
        answer, usage = await ask_model(body.provider, body.model, cfg, history, prompt, images)
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "Модель не ответила вовремя. Попробуйте ещё раз.") from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:900]) from exc
    with db() as con:
        con.execute("INSERT INTO messages(chat_id,user_id,role,content,created_at) VALUES(?,?,?,?,?)", (chat_id, uid, "assistant", answer, int(time.time())))
        con.execute("UPDATE chats SET updated_at=? WHERE id=?", (int(time.time()), chat_id))
    cost_info = add_usage(uid, usage, body.provider, body.model)
    return {"chat_id": chat_id, "answer": answer, "usage": usage, "cost": cost_info, "files": file_names}


@app.post("/api/tasks")
async def create_task(body: TaskIn, request: Request):
    uid = await get_user(request)
    ensure_config(uid, body.provider)
    task_id = str(uuid.uuid4())
    now = int(time.time())
    with db() as con:
        con.execute("INSERT INTO agent_tasks(id,user_id,prompt,provider,model,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)", (task_id, uid, body.prompt, body.provider, body.model, "queued", now, now))
    return {"ok": True, "task_id": task_id, "status": "queued", "message": "Задача поставлена в очередь сервера"}


@app.get("/api/tasks")
async def list_tasks(request: Request):
    uid = await get_user(request)
    with db() as con:
        rows = con.execute("SELECT id,prompt,provider,model,status,result,error,created_at,updated_at FROM agent_tasks WHERE user_id=? ORDER BY created_at DESC LIMIT 50", (uid,)).fetchall()
    return {"tasks": [dict(r) for r in rows]}


async def send_task_notification(user_id: str, task_id: str, status: str) -> None:
    if not BOT_TOKEN:
        return
    try:
        from aiogram import Bot
        bot = Bot(BOT_TOKEN)
        text = f"✅ AI-задача завершена.\nID: {task_id[:8]}" if status == "completed" else f"⚠️ AI-задача завершилась с ошибкой.\nID: {task_id[:8]}"
        await bot.send_message(int(user_id), text)
        await bot.session.close()
    except Exception as exc:
        log.info("Не удалось отправить уведомление для задачи %s: %s", task_id, exc)


async def task_worker() -> None:
    while True:
        task = None
        with db() as con:
            row = con.execute("SELECT * FROM agent_tasks WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
            if row:
                con.execute("UPDATE agent_tasks SET status='running',updated_at=? WHERE id=? AND status='queued'", (int(time.time()), row["id"]))
                task = dict(row)
        if not task:
            await asyncio.sleep(2)
            continue
        state = "failed"
        try:
            cfg = get_config(task["user_id"], task["provider"])
            if not cfg:
                raise RuntimeError("API-ключ этого провайдера удалён")
            # A bounded multi-pass agent: plan -> execute -> self-review. It can reason
            # autonomously while the Mini App is closed, but it cannot silently operate
            # the user's phone, browser, files or third-party accounts.
            plan_prompt = ("Ты автономный AI-агент. Разбей задачу на конкретные этапы, "
                           "определи необходимые входные данные и ограничения. Не выдумывай доступ к инструментам. "
                           "Верни короткий рабочий план.\n\nЗАДАЧА:\n" + task["prompt"])
            plan, usage1 = await ask_model(task["provider"], task["model"], cfg, [], plan_prompt)
            execute_prompt = ("Выполни задачу максимально полно, используя доступные тебе знания и контекст. "
                              "Следуй плану. Если для реального действия нужен недоступный инструмент, "
                              "честно укажи это и подготовь точные инструкции или готовый материал. "
                              "Не заявляй, что изменял внешние файлы, сайты или приложения.\n\nЗАДАЧА:\n" + task["prompt"] + "\n\nПЛАН:\n" + plan)
            result, usage2 = await ask_model(task["provider"], task["model"], cfg, [], execute_prompt)
            review_prompt = ("Проверь результат на полноту, ошибки, противоречия и невыполненные пункты. "
                             "Исправь найденное и выдай пользователю итоговый результат. Не добавляй выдуманных действий.\n\nЗАДАЧА:\n" + task["prompt"] + "\n\nПЛАН:\n" + plan + "\n\nЧЕРНОВИК:\n" + result)
            final_result, usage3 = await ask_model(task["provider"], task["model"], cfg, [], review_prompt)
            usage = {"input": usage1.get("input", 0)+usage2.get("input", 0)+usage3.get("input", 0), "output": usage1.get("output", 0)+usage2.get("output", 0)+usage3.get("output", 0)}
            known_costs = [x.get("cost") for x in (usage1, usage2, usage3) if x.get("cost") is not None]
            if known_costs:
                usage["cost"] = sum(float(x) for x in known_costs)
            add_usage(task["user_id"], usage, task["provider"], task["model"])
            result = "ПЛАН\n" + plan + "\n\nИТОГ\n" + final_result
            state = "completed"
            with db() as con:
                con.execute("UPDATE agent_tasks SET status=?,result=?,error='',updated_at=? WHERE id=?", (state, result, int(time.time()), task["id"]))
        except Exception as exc:
            with db() as con:
                con.execute("UPDATE agent_tasks SET status='failed',error=?,updated_at=? WHERE id=?", (str(exc)[:1000], int(time.time()), task["id"]))
        await send_task_notification(task["user_id"], task["id"], state)


# Telegram bot is optional while developing in a browser. Configure BOT_TOKEN + WEBAPP_URL for Telegram.
async def run_bot_and_server() -> None:
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level="info"))
    if BOT_TOKEN:
        if not WEBAPP_URL.startswith("https://"):
            raise RuntimeError("Для Telegram Mini App укажите публичный WEBAPP_URL с https:// в .env")
        from aiogram import Bot, Dispatcher
        from aiogram.filters import CommandStart
        from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
        bot = Bot(BOT_TOKEN)
        dp = Dispatcher()

        @dp.message(CommandStart())
        async def start_handler(message: Message):
            keyboard = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Открыть NEXA AI", web_app=WebAppInfo(url=WEBAPP_URL))]], resize_keyboard=True)
            await message.answer("Добро пожаловать в NEXA AI. Откройте приложение кнопкой ниже, добавьте API-ключ провайдера и выберите модель.", reply_markup=keyboard)

        await asyncio.gather(server.serve(), dp.start_polling(bot))
    else:
        if not ALLOW_LOCAL_DEMO:
            raise RuntimeError("BOT_TOKEN не задан. На публичном хостинге укажите токен Telegram-бота. Для локального теста явно задайте ALLOW_LOCAL_DEMO=true.")
        log.warning("BOT_TOKEN не задан: разрешён только локальный режим тестирования.")
        await server.serve()


if __name__ == "__main__":
    asyncio.run(run_bot_and_server())