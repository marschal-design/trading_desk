"""Canonical account_id → portable MT5 terminal exe path mapping.

Single source of truth for "which terminal serves which account". Used wherever a real
MT5 connection must attach to a SPECIFIC terminal — critical once >1 terminal runs at
once, since `mt5.initialize()` without a path attaches to an ambiguous/default terminal.

Terminal layout (v2 — one project folder, nothing loose in a user root):

    <mt5_home>/<account_id>/terminal64.exe

The base directory `mt5_home` is a USER choice, resolved in this order:

    1. `DESK_MT5_HOME` environment variable   (explicit override)
    2. a persisted `desk/state/mt5_home.cfg`  (written by the setup manager)
    3. default `<project>/desk/state/mt5-terminals`  (inside the project, gitignored)

So the same code runs on any machine regardless of whether the user puts the project
on C: or D: — the setup manager records the choice and everything follows it.

Mirrors INFRA.md. Demo terminals 1-6 + two live-test terminals.
"""

from __future__ import annotations

import os
from pathlib import Path

# The canonical account set — folder names are the account_ids (no spaces, no
# "Terminal N live" parsing). Dict for O(1) lookup via exe_for.
ACCOUNT_IDS: tuple[str, ...] = (
    "ic_demo_1",
    "ic_demo_2",
    "ic_demo_3",
    "ic_demo_4",
    "ic_demo_5",
    "ic_demo_6",
    "ic_live_test_1",
    "ic_live_test_2",
)

ENV_HOME = "DESK_MT5_HOME"
ENV_STATE_DIR = "DESK_STATE_DIR"
EXE_NAME = "terminal64.exe"

# <repo>/desk/state/ — this file lives at <repo>/desk/code/modules/terminal_manager/,
# so parents[3] is <repo>/desk. `DESK_STATE_DIR` lets tests / portable installs point
# the state folder somewhere else (resolved at import time).
_REPO_STATE_DIR = Path(__file__).resolve().parents[3] / "state"
_STATE_DIR = Path(os.environ[ENV_STATE_DIR]) if os.environ.get(ENV_STATE_DIR) else _REPO_STATE_DIR
_HOME_CONFIG = _STATE_DIR / "mt5_home.cfg"
_DEFAULT_HOME = _STATE_DIR / "mt5-terminals"


def state_dir() -> Path:
    """The desk state folder (DESK_STATE_DIR → <repo>/desk/state)."""
    return _STATE_DIR


def home_config_path() -> Path:
    """Where the setup manager persists the user's mt5_home choice."""
    return _HOME_CONFIG


def default_home() -> Path:
    """Default MT5 terminals folder when nothing is configured."""
    return _DEFAULT_HOME


def _read_home_config() -> Path | None:
    """Read the persisted mt5_home from the setup manager, if present."""
    try:
        text = _HOME_CONFIG.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    return Path(text)


def mt5_home() -> Path:
    """Resolve the MT5 terminals base directory (env → config → default)."""
    env = os.environ.get(ENV_HOME)
    if env:
        return Path(env)
    configured = _read_home_config()
    if configured is not None:
        return configured
    return _DEFAULT_HOME


def terminal_exe_path(account_id: str) -> Path:
    """Absolute path to `terminal64.exe` for an account."""
    return mt5_home() / account_id / EXE_NAME


TERMINAL_EXE_PATHS: dict[str, str] = {
    account_id: str(terminal_exe_path(account_id)) for account_id in ACCOUNT_IDS
}


def exe_for(account_id: str) -> str | None:
    """Terminal exe path for an account (resolved at call time), or None if unknown."""
    if account_id not in ACCOUNT_IDS:
        return None
    return str(terminal_exe_path(account_id))
