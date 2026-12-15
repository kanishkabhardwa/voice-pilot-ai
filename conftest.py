"""Make the repository root importable so ``pytest`` works from any directory.

``python -m pytest`` adds the current directory to ``sys.path``; the plain
``pytest`` console script does not, which made tests/test_app.py fail during
collection with ``ModuleNotFoundError: No module named 'backend'``.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
