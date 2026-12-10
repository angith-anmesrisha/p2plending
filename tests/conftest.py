"""Pytest bootstrap so tests run seamlessly both inside Fintech/peerquad and cloned p2plending/ roots."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_PQ_DIR = Path(__file__).resolve().parent.parent
if (_PQ_DIR.parent / "peerquad" / "config.py").is_file():
    if str(_PQ_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_PQ_DIR.parent))
elif "peerquad" not in sys.modules:
    _pkg = types.ModuleType("peerquad")
    _pkg.__path__ = [str(_PQ_DIR)]
    _pkg.__package__ = "peerquad"
    sys.modules["peerquad"] = _pkg
