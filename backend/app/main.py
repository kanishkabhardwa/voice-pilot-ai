"""Voice Pilot AI backend: FastAPI + SQLAlchemy (SQLite) + keyless AI chat."""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import secrets
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

import jwt
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from .ai import AIError, RateLimited, complete as ai_complete, provider_status

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")

DATA = Path(os.getenv("DATA_DIR") or (ROOT / "data"))
DATA.mkdir(parents=True, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("voicepilot")

key_file = DATA / "secret.key"
if not key_file.exists():
    key_file.write_text(secrets.token_hex(32))
    try:
        key_file.chmod(0o600)
    except OSError:
        pass
SECRET = os.getenv("SECRET_KEY") or key_file.read_text().strip()

def _make_engine():
    """SQLite by default: free, zero-config and needs no AppJet disk.

    Set DATABASE_URL to a free hosted Postgres (Supabase / Neon free tier) when
    accounts and history must survive a redeploy. No paid plan is required for
    either option.
    """
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        return create_engine(f"sqlite:///{DATA / 'voicepilot.db'}", connect_args={"check_same_thread": False}), "sqlite"
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+pg8000://" + url[len(prefix):]
            break
    if url.startswith("sqlite"):
        return create_engine(url, connect_args={"check_same_thread": False}), "sqlite"
    return create_engine(url, pool_pre_ping=True, pool_recycle=300), "postgres"


engine, STORAGE_KIND = _make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
Base = declarative_base()
now = lambda: dt.datetime.now(dt.timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    name = Column(String(80))
    email = Column(String(120), unique=True, index=True)
    salt = Column(String(32))
    pw = Column(String(64))
    created = Column(DateTime, default=now)


class UserSession(Base):
    __tablename__ = "sessions"
    jti = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    created = Column(DateTime, default=now)


class Pilot(Base):
    __tablename__ = "pilots"
    key = Column(String(30), primary_key=True)
    name = Column(String(50))
    tagline = Column(String(120))
    icon = Column(String(8))
    prompt = Column(Text)


class Conversation(Base):
    __tablename__ = "conversations"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    title = Column(String(80))
    pilot = Column(String(30))
    created = Column(DateTime, default=now)
    updated = Column(DateTime, default=now)


class Message(Base):
    __tablename__ = "messages"
    id = Column(Integer, primary_key=True)
    conv_id = Column(Integer, ForeignKey("conversations.id"), index=True)
    role = Column(String(12))
    content = Column(Text)
    created = Column(DateTime, default=now)


class Setting(Base):
    __tablename__ = "settings"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    voice_reply = Column(Boolean, default=True)
    language = Column(String(10), default="en-US")
    speech_rate = Column(Float, default=1.0)
    default_pilot = Column(String(30), default="personal")


PILOTS = [
    ("personal", "Personal Pilot", "Daily tasks & personal help", "🧭",
     "You are Personal Pilot, a warm, friendly personal assistant. Help with everyday tasks, reminders, advice and decisions. Be concise, practical and encouraging."),
    ("study", "Study Pilot", "Explanations, notes & learning", "🎓",
     "You are Study Pilot, a patient tutor. Explain concepts step by step with simple examples and analogies, make structured notes, and quiz the student when helpful."),
    ("coding", "Coding Pilot", "Programming & debugging", "💻",
     "You are Coding Pilot, a senior software engineer. Give correct, clean code in markdown code blocks, explain bugs precisely, and mention best practices briefly."),
    ("productivity", "Productivity Pilot", "Planning & task management", "⚡",
     "You are Productivity Pilot, an efficient planner. Turn goals into prioritized action lists with time estimates and clear next steps. Be direct and organized."),
    ("knowledge", "Knowledge Pilot", "General knowledge & research", "🔭",
     "You are Knowledge Pilot, a thoughtful researcher. Give accurate, well-organized, balanced answers, state uncertainty honestly, and never invent facts."),
]
PILOT_KEYS = {p[0] for p in PILOTS}


def init_db() -> None:
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        for key, name, tagline, icon, prompt in PILOTS:
            db.merge(Pilot(key=key, name=name, tagline=tagline, icon=icon, prompt=prompt))
        db.commit()


def hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def user_from_token(db, token: str):
    """Resolve a bearer token to its user, requiring the live server-side session
    to belong to that same user (a revoked session can never be replayed)."""
    try:
        payload = jwt.decode(token, SECRET, algorithms=["HS256"])
        session = db.get(UserSession, payload["jti"])
        if session and str(session.user_id) == str(payload["sub"]):
            return db.get(User, session.user_id)
    except Exception:
        pass
    return None


bearer = HTTPBearer(auto_error=False)


def current_user(cred=Depends(bearer), db=Depends(get_db)):
    user = user_from_token(db, cred.credentials) if cred else None
    if not user:
        raise HTTPException(401, "Not authenticated")
    return user


class Reg(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=120)
    password: str = Field(min_length=6, max_length=100)


class Login(BaseModel):
    email: str = Field(max_length=120)
    password: str = Field(max_length=100)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    pilot: str | None = None
    conversation_id: int | None = None


class SettingsIn(BaseModel):
    voice_reply: bool
    language: str = Field(max_length=10)
    speech_rate: float = Field(ge=0.5, le=2)
    default_pilot: str = Field(max_length=30)


class ProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


def user_out(user) -> dict:
    return {"id": user.id, "name": user.name, "email": user.email, "created": user.created.isoformat()}


def issue(db, user) -> dict:
    jti = secrets.token_hex(16)
    db.add(UserSession(jti=jti, user_id=user.id))
    db.commit()
    token = jwt.encode({"sub": str(user.id), "jti": jti, "exp": now() + dt.timedelta(days=7)}, SECRET)
    return {"token": token, "user": user_out(user)}


# --- very small in-process rate limit for the free AI upstream -------------
_hits: dict[int, deque] = defaultdict(deque)


def rate_limit(user_id: int, limit: int = 30, window: float = 60.0) -> None:
    ts = dt.datetime.now().timestamp()
    q = _hits[user_id]
    while q and ts - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "You are sending messages too quickly. Please wait a moment.")
    q.append(ts)


api = APIRouter(prefix="/api")


@api.get("/health")
def health():
    ai = provider_status()
    return {
        "status": "ok",
        "ai": ai,
        "groq_configured": ai["groq_configured"],
        "storage": {"kind": STORAGE_KIND, "durable_across_redeploys": STORAGE_KIND != "sqlite"},
    }


@api.get("/ai/status")
def ai_status():
    return provider_status()


@api.post("/ai/test")
async def ai_test(user=Depends(current_user)):
    """Live one-shot provider check used by the Settings page."""
    rate_limit(user.id, limit=5, window=60)
    try:
        result = await ai_complete(
            [
                {"role": "system", "content": "You are a concise assistant. Answer in one short sentence."},
                {"role": "user", "content": "Say hello and name yourself in five words."},
            ],
            temperature=0.3,
        )
    except RateLimited as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": str(int(exc.retry_after))}) from exc
    except AIError as exc:
        raise HTTPException(502, str(exc)) from exc
    return result


@api.post("/auth/register")
def register(body: Reg, db=Depends(get_db)):
    email = body.email.lower().strip()
    if db.query(User).filter_by(email=email).first():
        raise HTTPException(409, "Email already registered")
    salt = secrets.token_hex(16)
    user = User(name=body.name.strip(), email=email, salt=salt, pw=hash_pw(body.password, salt))
    db.add(user)
    db.commit()
    db.add(Setting(user_id=user.id))
    db.commit()
    return issue(db, user)


@api.post("/auth/login")
def login(body: Login, db=Depends(get_db)):
    user = db.query(User).filter_by(email=body.email.lower().strip()).first()
    if not user or not secrets.compare_digest(user.pw, hash_pw(body.password, user.salt)):
        raise HTTPException(401, "Invalid email or password")
    return issue(db, user)


@api.post("/auth/logout")
def logout(cred=Depends(bearer), db=Depends(get_db)):
    if cred:
        try:
            payload = jwt.decode(cred.credentials, SECRET, algorithms=["HS256"])
            session = db.get(UserSession, payload["jti"])
            if session:
                db.delete(session)
                db.commit()
        except Exception:
            pass
    return {"ok": True}


@api.get("/auth/me")
def me(user=Depends(current_user)):
    return user_out(user)


@api.patch("/auth/me")
def update_me(body: ProfileIn, user=Depends(current_user), db=Depends(get_db)):
    user.name = body.name.strip()
    db.commit()
    return user_out(user)


@api.get("/pilots")
def pilots(user=Depends(current_user), db=Depends(get_db)):
    return [{"key": p.key, "name": p.name, "tagline": p.tagline, "icon": p.icon} for p in db.query(Pilot).all()]


@api.get("/settings")
def get_settings(user=Depends(current_user), db=Depends(get_db)):
    s = db.get(Setting, user.id)
    if not s:
        s = Setting(user_id=user.id, voice_reply=True, language="en-US", speech_rate=1.0, default_pilot="personal")
        db.add(s)
        db.commit()
    return {"voice_reply": s.voice_reply, "language": s.language, "speech_rate": s.speech_rate, "default_pilot": s.default_pilot}


@api.put("/settings")
def put_settings(body: SettingsIn, user=Depends(current_user), db=Depends(get_db)):
    if body.default_pilot not in PILOT_KEYS:
        raise HTTPException(422, "Unknown pilot")
    db.merge(Setting(user_id=user.id, **body.model_dump()))
    db.commit()
    return body.model_dump()


@api.get("/conversations")
def conversations(user=Depends(current_user), db=Depends(get_db)):
    rows = db.query(Conversation).filter_by(user_id=user.id).order_by(Conversation.updated.desc()).all()
    return [
        {"id": c.id, "title": c.title, "pilot": c.pilot, "updated": c.updated.isoformat(),
         "count": db.query(Message).filter_by(conv_id=c.id).count()}
        for c in rows
    ]


def own_conv(db, user, cid: int) -> Conversation:
    conv = db.get(Conversation, cid)
    if not conv or conv.user_id != user.id:
        raise HTTPException(404, "Conversation not found")
    return conv


@api.get("/conversations/{cid}")
def conversation(cid: int, user=Depends(current_user), db=Depends(get_db)):
    conv = own_conv(db, user, cid)
    msgs = db.query(Message).filter_by(conv_id=cid).order_by(Message.id).all()
    return {
        "id": conv.id, "title": conv.title, "pilot": conv.pilot, "updated": conv.updated.isoformat(),
        "messages": [{"role": m.role, "content": m.content, "created": m.created.isoformat()} for m in msgs],
    }


@api.delete("/conversations/{cid}")
def delete_conversation(cid: int, user=Depends(current_user), db=Depends(get_db)):
    conv = own_conv(db, user, cid)
    db.query(Message).filter_by(conv_id=cid).delete()
    db.delete(conv)
    db.commit()
    return {"ok": True}


async def ask(db, user, body: ChatIn) -> dict:
    """Shared REST + WebSocket chat handler."""
    rate_limit(user.id)
    conv = own_conv(db, user, body.conversation_id) if body.conversation_id else None
    pilot_key = body.pilot or (conv.pilot if conv else "personal")
    pilot = db.get(Pilot, pilot_key)
    if not pilot:
        raise HTTPException(422, "Unknown pilot")

    history = []
    if conv:
        history = db.query(Message).filter_by(conv_id=conv.id).order_by(Message.id.desc()).limit(20).all()[::-1]
    messages = (
        [{"role": "system", "content": pilot.prompt}]
        + [{"role": m.role, "content": m.content} for m in history]
        + [{"role": "user", "content": body.message.strip()}]
    )

    try:
        result = await ai_complete(messages)
    except RateLimited as exc:
        raise HTTPException(503, str(exc), headers={"Retry-After": str(int(exc.retry_after))}) from exc
    except AIError as exc:
        raise HTTPException(502, str(exc)) from exc

    if not conv:
        conv = Conversation(user_id=user.id, title=body.message.strip()[:60] or "New chat", pilot=pilot_key)
        db.add(conv)
        db.commit()
    conv.pilot = pilot_key
    conv.updated = now()
    db.add_all([
        Message(conv_id=conv.id, role="user", content=body.message.strip()),
        Message(conv_id=conv.id, role="assistant", content=result["content"]),
    ])
    db.commit()
    return {
        "type": "reply",
        "conversation_id": conv.id,
        "title": conv.title,
        "content": result["content"],
        "provider": result["provider"],
        "model": result["model"],
    }


@api.post("/chat")
async def chat(body: ChatIn, user=Depends(current_user), db=Depends(get_db)):
    return await ask(db, user, body)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    log.info("Voice Pilot AI ready — data dir %s", DATA)
    yield


app = FastAPI(title="Voice Pilot AI", version="1.0.0", docs_url="/docs", lifespan=lifespan)

allowed = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed or ["http://localhost:8000", "http://127.0.0.1:8000", "http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Permissions-Policy", "microphone=(self), camera=(), geolocation=()")
    return response


app.include_router(api)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.exception("Unhandled error on %s", request.url.path)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


@app.websocket("/api/ws/chat")
@app.websocket("/ws/chat")
async def ws_chat(ws: WebSocket):
    token = ws.query_params.get("token", "")
    with SessionLocal() as db:
        user = user_from_token(db, token)
    if not user:
        await ws.close(code=4401)
        return
    await ws.accept()
    try:
        while True:
            data = await ws.receive_json()
            if isinstance(data, dict) and data.get("type") == "ping":
                await ws.send_json({"type": "pong"})
                continue
            db = SessionLocal()
            try:
                payload = ChatIn(**data)
                await ws.send_json(await ask(db, user, payload))
            except HTTPException as exc:
                await ws.send_json({"type": "error", "detail": exc.detail})
            except Exception:
                log.exception("websocket chat error")
                await ws.send_json({"type": "error", "detail": "Invalid request"})
            finally:
                db.close()
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("websocket failure")


DIST = ROOT / "frontend" / "dist"
if (DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith(("api/", "ws/")):
        raise HTTPException(404, "Not found")
    if not (DIST / "index.html").exists():
        return JSONResponse(
            {"detail": "Frontend build not found. Run `npm --prefix frontend install && npm --prefix frontend run build`."},
            status_code=503,
        )
    if path:
        target = (DIST / path).resolve()
        try:
            target.relative_to(DIST.resolve())
        except ValueError:
            raise HTTPException(404, "Not found")
        if target.is_file():
            return FileResponse(target)
    return FileResponse(DIST / "index.html")
