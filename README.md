# Voice Pilot AI

AI voice assistant with 5 pilots (Personal, Study, Coding, Productivity, Knowledge).
React + Vite frontend, FastAPI backend, SQLite, and a **free keyless AI engine**.
Everything runs on **one URL: http://localhost:8000**.

## What you need
Python 3.10+ and Node.js LTS. **No API key, no account, no payment.**

The AI engine is [Pollinations.AI](https://pollinations.ai), a free managed
inference service that is called server-side without credentials. If it is ever
unreachable the app retries with a second keyless transport, and finally with
Groq — but only if you choose to set `GROQ_API_KEY` yourself.

## Run locally
1. `python run.py` (or double-click `start.bat`, or VS Code → Run and Debug → **Voice Pilot AI**)
2. First run creates `.venv`, installs dependencies and builds the frontend (a few minutes).
3. The browser opens at http://localhost:8000 — register an account and chat.

Stop with **Ctrl+C**.

**Voice:** use Chrome or Edge (Firefox has no speech recognition). Allow the
microphone. Speech *recognition* needs internet; speech *output* is local.

## Structure
```
run.py                     launcher (venv, deps, frontend build, uvicorn)
backend/app/main.py        FastAPI: auth, pilots, chat (REST + WebSocket), static SPA
backend/app/ai.py          keyless provider chain (Pollinations → Pollinations text → optional Groq)
frontend/src/App.jsx       React app (landing, auth, dashboard, chat, voice, history, settings)
frontend/src/styles.css    design system (dark purple/blue)
tests/test_app.py          end-to-end test: register → chat → history → settings → WebSocket
data/                      SQLite DB + generated JWT secret (created at runtime)
Dockerfile                 production image (Alpine, non-root, port 8000)
```

## API (all under `/api`, docs at `/docs`)
`POST /auth/register|login|logout` · `GET|PATCH /auth/me` · `GET /pilots` ·
`POST /chat` · `GET /conversations`, `GET|DELETE /conversations/{id}` ·
`GET|PUT /settings` · `GET /ai/status` · `POST /ai/test` · WebSocket `/ws/chat?token=…`

## Environment variables (all optional)
| Name | Purpose |
| --- | --- |
| `PORT` | server port (default `8000`) |
| `DATA_DIR` | SQLite + secret location (default `./data`) |
| `SECRET_KEY` | JWT signing secret (auto-generated in `data/secret.key` if unset) |
| `AI_MODEL` | Pollinations model (default `openai`) |
| `GROQ_API_KEY` | optional: use Groq instead of the keyless engine |
| `ALLOWED_ORIGINS` | comma-separated extra CORS origins |

## Tests
`python -m pytest -q` — exercises the real AI provider plus auth, persistence,
settings and the WebSocket chat path.

## Deploy
`docker build -t voice-pilot-ai . && docker run -p 8000:8000 voice-pilot-ai`
The container serves the built frontend and API on `0.0.0.0:8000` as a non-root user.
SQLite lives in `DATA_DIR`; attach a persistent disk there if you need history to
survive redeploys.

## Notes / limits
- Free engine = best-effort availability and no SLA; replies can occasionally be slow.
- Speech recognition is browser-side, so it depends on the browser and its network.
- Registration is open by design; there is no email verification or password reset yet.
