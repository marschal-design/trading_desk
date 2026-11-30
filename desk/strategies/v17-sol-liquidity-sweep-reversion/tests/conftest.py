"""V17 SOL Liquidity Sweep Reversion — pytest bootstrap.

Wires sys.path so that:
  - platform modules (`modules.*`, `db.*`) resolve from desk/code/
  - shared helpers (`strategies._shared.*`) resolve from desk/
  - template strategy.py is importable as `v17_strategy`
  - this tests/ directory itself is on sys.path so `_helpers.py` is importable

Test helpers (MockAccountHandle, make_bar, etc.) live in `_helpers.py` —
import them directly from there, not from conftest.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_TEMPLATE_DIR = _HERE.parent
_DESK_DIR = _TEMPLATE_DIR.parent.parent  # desk/
_CODE_DIR = _DESK_DIR / "code"

for p in (str(_CODE_DIR), str(_DESK_DIR), str(_HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

# ---------- Dynamic load of strategy.py (hyphenated folder name) ----------

_spec = importlib.util.spec_from_file_location(
    "v17_strategy", _TEMPLATE_DIR / "strategy.py",
)
v17_strategy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v17_strategy)
sys.modules["v17_strategy"] = v17_strategy
