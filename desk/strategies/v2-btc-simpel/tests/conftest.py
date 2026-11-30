"""V2 BTC Simpel — pytest bootstrap (mirrors V17 pattern).

Wires sys.path so platform modules (`modules.*`, `db.*`) resolve from desk/code/,
shared helpers from desk/, the template strategy.py is importable as `v2_strategy`,
and this tests/ dir is on path so `_helpers.py` imports.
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

_spec = importlib.util.spec_from_file_location("v2_strategy", _TEMPLATE_DIR / "strategy.py")
v2_strategy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(v2_strategy)
sys.modules["v2_strategy"] = v2_strategy
