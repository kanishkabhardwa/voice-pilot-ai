"""End-to-end checks for Voice Pilot AI (auth -> pilots -> chat -> history -> settings).

The chat assertions call the real configured AI provider; nothing is mocked.
Run with:  python -m pytest -q
"""
import os
import tempfile
import uuid

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="vp-test-")
os.environ.pop("GROQ_API_KEY", None)
# Free lanes are shared per IP, so allow the app to wait out a short throttle
# exactly as it does for a real user instead of failing the assertion.
os.environ.setdefault("AI_MAX_WAIT", "90")
os.environ.setdefault("AI_WAIT_ROUNDS", "3")
os.environ.setdefault("AI_HEDGE_DELAY", "4")

from fastapi.testclient import TestClient  # noqa: E402

from backend.app.main import app  # noqa: E402

LIVE_PROVIDERS = {"llm7", "pollinations", "pollinations-text", "groq"}


def auth_headers(client):
    creds = {"name": "Test Pilot", "email": f"pilot-{uuid.uuid4().hex[:10]}@example.com", "password": "secret123"}
    res = client.post("/api/auth/register", json=creds)
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_reports_keyless_engine():
    with TestClient(app) as client:
        res = client.get("/api/health")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        assert data["ai"]["primary"]["id"] in {"pollinations-text", "llm7", "pollinations"}
        assert data["ai"]["primary"]["requires_api_key"] is False
        assert data["ai"]["keyless"] is True
        assert data["storage"]["kind"] in {"sqlite", "postgres"}


def test_full_user_journey_with_real_ai():
    with TestClient(app) as client:
        headers = auth_headers(client)

        pilots = client.get("/api/pilots", headers=headers)
        assert pilots.status_code == 200
        keys = {p["key"] for p in pilots.json()}
        assert keys == {"personal", "study", "coding", "productivity", "knowledge"}

        # real provider round trip
        res = client.post("/api/chat", headers=headers, json={"message": "In one short sentence, what is 2+2?", "pilot": "study"})
        assert res.status_code == 200, res.text
        reply = res.json()
        assert reply["content"].strip()
        assert reply["provider"] in LIVE_PROVIDERS
        conv_id = reply["conversation_id"]

        # conversation persisted with both turns
        conv = client.get(f"/api/conversations/{conv_id}", headers=headers)
        assert conv.status_code == 200
        messages = conv.json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[1]["content"] == reply["content"]

        listing = client.get("/api/conversations", headers=headers).json()
        assert any(c["id"] == conv_id and c["count"] == 2 for c in listing)

        # follow-up keeps context in the same conversation
        follow = client.post("/api/chat", headers=headers, json={"message": "And what is that plus one?", "conversation_id": conv_id})
        assert follow.status_code == 200, follow.text
        assert follow.json()["conversation_id"] == conv_id
        assert len(client.get(f"/api/conversations/{conv_id}", headers=headers).json()["messages"]) == 4

        # settings round trip
        settings = client.get("/api/settings", headers=headers).json()
        assert settings["default_pilot"] == "personal"
        updated = client.put("/api/settings", headers=headers,
                             json={**settings, "default_pilot": "coding", "speech_rate": 1.2, "voice_reply": False})
        assert updated.status_code == 200, updated.text
        assert client.get("/api/settings", headers=headers).json()["default_pilot"] == "coding"
        assert client.put("/api/settings", headers=headers,
                          json={**settings, "default_pilot": "nope"}).status_code == 422

        # websocket chat path used by the UI
        with client.websocket_connect(f"/ws/chat?token={headers['Authorization'].split()[1]}") as ws:
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"
            ws.send_json({"message": "Reply with the single word: ready", "pilot": "personal"})
            data = ws.receive_json()
            assert data["type"] == "reply", data
            assert data["content"].strip()
            assert data["conversation_id"]

        # authorization boundary
        assert client.get("/api/conversations").status_code == 401
        assert client.get("/api/conversations/999999", headers=headers).status_code == 404


def test_ai_probe_endpoint():
    with TestClient(app) as client:
        headers = auth_headers(client)
        res = client.post("/api/ai/test", headers=headers)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["content"].strip()
        assert body["provider"] in LIVE_PROVIDERS


def test_spa_shell_is_served_when_built():
    with TestClient(app) as client:
        res = client.get("/")
        if res.status_code == 503:
            return  # frontend not built in this environment
        assert res.status_code == 200
        assert "Voice Pilot" in res.text


def test_replies_are_generated_not_cached():
    """The same prompt twice must still be generated live by a real model."""
    with TestClient(app) as client:
        headers = auth_headers(client)
        prompt = {"message": "Name one planet in our solar system. One word only.", "pilot": "knowledge"}
        first = client.post("/api/chat", headers=headers, json=prompt)
        assert first.status_code == 200, first.text
        second = client.post("/api/chat", headers=headers, json=prompt)
        assert second.status_code == 200, second.text
        a, b = first.json(), second.json()
        assert a["content"].strip() and b["content"].strip()
        assert a["provider"] in LIVE_PROVIDERS and b["provider"] in LIVE_PROVIDERS
        assert not a.get("cached") and not b.get("cached"), "replies must be generated, not replayed from a cache"
        assert a["conversation_id"] != b["conversation_id"]

        # a different question must give a different answer, not fixed text
        other = client.post("/api/chat", headers=headers,
                            json={"message": "What colour is a clear daytime sky? One word only.", "pilot": "knowledge"})
        assert other.status_code == 200, other.text
        assert other.json()["content"].strip().lower() != a["content"].strip().lower()


def test_signup_login_sessions_and_logout():
    with TestClient(app) as client:
        creds = {"name": "Session Pilot", "email": f"sess-{uuid.uuid4().hex[:10]}@example.com", "password": "secret123"}
        reg = client.post("/api/auth/register", json=creds)
        assert reg.status_code == 200, reg.text
        headers = {"Authorization": "Bearer " + reg.json()["token"]}
        assert client.get("/api/auth/me", headers=headers).json()["email"] == creds["email"]

        assert client.post("/api/auth/register", json=creds).status_code == 409      # duplicate signup
        assert client.post("/api/auth/login", json={**creds, "password": "wrong"}).status_code == 401

        login = client.post("/api/auth/login", json={"email": creds["email"], "password": creds["password"]})
        assert login.status_code == 200, login.text
        fresh = {"Authorization": "Bearer " + login.json()["token"]}
        assert client.get("/api/auth/me", headers=fresh).status_code == 200

        # logout revokes only that session
        assert client.post("/api/auth/logout", headers=fresh).status_code == 200
        assert client.get("/api/auth/me", headers=fresh).status_code == 401
        assert client.get("/api/auth/me", headers=headers).status_code == 200
        assert client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_conversations_are_private_to_their_owner():
    with TestClient(app) as client:
        owner = auth_headers(client)
        res = client.post("/api/chat", headers=owner, json={"message": "Say hello in one short sentence.", "pilot": "personal"})
        assert res.status_code == 200, res.text
        cid = res.json()["conversation_id"]
        intruder = auth_headers(client)
        assert client.get(f"/api/conversations/{cid}", headers=intruder).status_code == 404
        assert all(c["id"] != cid for c in client.get("/api/conversations", headers=intruder).json())


def test_storage_is_free_and_configurable(monkeypatch):
    from backend.app import main as main_mod

    with TestClient(app) as client:
        storage = client.get("/api/health").json()["storage"]
        assert storage["kind"] == "sqlite"          # no DATABASE_URL in tests: zero-config free storage
        assert storage["durable_across_redeploys"] is False

    pytest = __import__("pytest")
    pytest.importorskip("pg8000")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pw@db.example.com:5432/voicepilot")
    engine, kind = main_mod._make_engine()
    assert kind == "postgres"
    assert engine.url.drivername == "postgresql+pg8000"   # free hosted Postgres (Supabase/Neon) supported
    monkeypatch.delenv("DATABASE_URL")
    assert main_mod._make_engine()[1] == "sqlite"
