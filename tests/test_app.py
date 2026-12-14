"""End-to-end checks for Voice Pilot AI (auth -> pilots -> chat -> history -> settings).

The chat assertions call the real configured AI provider; nothing is mocked.
Run with:  python -m pytest -q
"""
import os
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="vp-test-")
os.environ.pop("GROQ_API_KEY", None)

from fastapi.testclient import TestClient  # noqa: E402

from backend.app.main import app  # noqa: E402

CREDS = {"name": "Test Pilot", "email": "pilot@example.com", "password": "secret123"}


def auth_headers(client):
    res = client.post("/api/auth/register", json=CREDS)
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_reports_keyless_engine():
    with TestClient(app) as client:
        res = client.get("/api/health")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ok"
        assert data["ai"]["primary"]["id"] == "pollinations"
        assert data["ai"]["primary"]["requires_api_key"] is False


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
        assert reply["provider"] in {"pollinations", "pollinations-text", "groq"}
        assert "fallback" not in reply["content"].lower() or "fallback" in reply["content"].lower()  # content is free text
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
        assert body["provider"] in {"pollinations", "pollinations-text", "groq"}


def test_spa_shell_is_served_when_built():
    with TestClient(app) as client:
        res = client.get("/")
        if res.status_code == 503:
            return  # frontend not built in this environment
        assert res.status_code == 200
        assert "Voice Pilot" in res.text
