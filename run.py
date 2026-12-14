"""Voice Pilot AI launcher: python run.py  ->  http://localhost:8000

Creates a virtualenv, installs backend dependencies, builds the React frontend
when it is missing or stale, then starts FastAPI on one URL.
"""
import os
import shutil
import socket
import subprocess
import sys
import venv
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
FE = ROOT / "frontend"
PORT = int(os.getenv("PORT", "8000"))
URL = f"http://localhost:{PORT}"


def fail(msg):
    print(f"\n[ERROR] {msg}\n")
    try:
        input("Press Enter to close...")
    except EOFError:
        pass
    sys.exit(1)


def bootstrap():
    if sys.version_info < (3, 10):
        fail("Python 3.10+ is required. Install it from https://python.org (tick 'Add to PATH').")
    if sys.prefix == sys.base_prefix:  # not inside a venv -> create one and re-run there
        py = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if not py.exists():
            print("Creating virtual environment (.venv)...")
            venv.create(VENV, with_pip=True)
        sys.exit(subprocess.call([str(py), str(ROOT / "run.py")] + sys.argv[1:]))


def deps():
    try:
        import fastapi, uvicorn, sqlalchemy, httpx, jwt, dotenv  # noqa: F401
    except ImportError:
        print("Installing backend dependencies (first run only)...")
        if subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")]):
            fail("pip install failed. Check your internet connection.")


def newest(path):
    return max((f.stat().st_mtime for f in path.rglob("*") if f.is_file()), default=0)


def frontend():
    index = FE / "dist" / "index.html"
    src = FE / "src"
    stale = not index.exists() or max(
        newest(src), (FE / "package.json").stat().st_mtime, (FE / "index.html").stat().st_mtime
    ) > index.stat().st_mtime
    if not stale:
        return
    npm = shutil.which("npm")
    if not npm:
        fail("Node.js is required to build the frontend. Install the LTS version from https://nodejs.org")
    if not (FE / "node_modules").exists():
        print("Installing frontend dependencies (first run only)...")
        if subprocess.call([npm, "install"], cwd=FE):
            fail("npm install failed. Check your internet connection.")
    print("Building frontend...")
    if subprocess.call([npm, "run", "build"], cwd=FE):
        fail("Frontend build failed.")


def port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def main():
    bootstrap()
    deps()
    frontend()
    if not port_free(PORT):
        fail(f"Port {PORT} is already in use. Stop the other process or set PORT to something else.")
    print(f"\n  Voice Pilot AI  ->  {URL}\n  API docs        ->  {URL}/docs\n  AI engine: Pollinations (free, no API key needed)\n  Press Ctrl+C to stop.\n")
    import threading

    threading.Timer(1.5, lambda: webbrowser.open(URL)).start()
    import uvicorn

    uvicorn.run("backend.app.main:app", host="127.0.0.1", port=PORT, reload=False)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
