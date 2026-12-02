"""Pytest bootstrap: ensure the repository root is importable so that
``import app.main`` works regardless of the invocation directory."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
