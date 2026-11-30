"""enable_autotrading — programmatically turn on MT5 AutoTrading (MUSTDO #8).

WHY THIS IS UI-AUTOMATION (not config): verified 9.G/2026-06 that MT5's AutoTrading
toggle is NOT settable via the startup `/config:` file — `[Common] ExpertsEnable` and
`[StartUp] AllowLiveTrading` both load but do NOT flip the toolbar on build 5660. MT5
makes the AutoTrading gate a deliberate client-side switch (Ctrl+E / toolbar / Options),
not remotely settable — a safety feature. So the only working programmatic route is to
send Ctrl+E to the terminal's MAIN window. CONFIRMED WORKING: trade_allowed False→True.

Flow per account (idempotent + self-verifying):
  1. ensure the terminal is running + LOGGED IN + connected (via the running session;
     credentials from credential_manager only if a fresh login config is needed).
  2. attach to the terminal's MT5 IPC, read terminal_info().trade_allowed.
  3. if already True → done (no-op).
  4. else find the MAIN window (NOT the 'Inloggen'/login dialog) by pid, set focus,
     send Ctrl+E, re-check trade_allowed; retry a couple of times.

Requires a visible desktop (UI automation). Not CI-testable end-to-end — the pure
helpers (window-pick predicate) are unit-tested; the live flow is run on the machine.

Usage:
  python -m scripts.enable_autotrading --account ic_demo_5
  python -m scripts.enable_autotrading --account ic_demo_5 --already-running   # skip spawn
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402
REPO_ROOT = _CODE_ROOT.parent.parent

# Canonical account → terminal exe mapping (single source of truth; INFRA.md).
from modules.terminal_manager.terminal_paths import TERMINAL_EXE_PATHS as _EXE_PATHS

_LOGIN_DIALOG_MARKERS = ("inloggen", "login", "open an account", "openen")


def is_main_window(title: str) -> bool:
    """True if a window title looks like the MT5 MAIN window, not a login/aux dialog.

    The main window title carries the account and server (e.g. '12345678 - Broker-Demo:
    …'); login dialogs say 'Inloggen'/'Login'. Empty/IME/GDI helper windows are excluded.
    """
    t = (title or "").strip()
    if not t:
        return False
    low = t.lower()
    if any(m in low for m in _LOGIN_DIALOG_MARKERS):
        return False
    if low.startswith(("default ime", "gdi+", "msctfime")):
        return False
    # main window has a real, descriptive title (account/server/MetaTrader)
    return len(t) > 3


def _terminal_pids(exe_path: str):  # noqa: ANN201
    import psutil

    return [
        p.pid
        for p in psutil.process_iter(["pid", "exe"])
        if (p.info.get("exe") or "").lower() == exe_path.lower()
    ]


def _wait_connected(exe_path: str, timeout_s: float = 60.0):  # noqa: ANN201
    """Poll MT5 IPC until terminal_info().connected. Returns trade_allowed or None."""
    import MetaTrader5 as mt5

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if mt5.initialize(path=exe_path, portable=True, timeout=5000):
            t = mt5.terminal_info()
            if t and t.connected:
                allowed = t.trade_allowed
                mt5.shutdown()
                return allowed
            mt5.shutdown()
        time.sleep(2)
    return None


def _send_ctrl_e(exe_path: str) -> bool:
    """Find the main window across the terminal's pids, focus it, send Ctrl+E."""
    from pywinauto import Application
    from pywinauto.keyboard import send_keys

    for pid in _terminal_pids(exe_path):
        try:
            app = Application(backend="win32").connect(process=pid, timeout=5)
            main = next((w for w in app.windows() if is_main_window(w.window_text())), None)
            if main is None:
                continue
            main.set_focus()
            time.sleep(0.5)
            send_keys("^e")
            return True
        except Exception as e:  # noqa: BLE001
            print(f"   pid {pid}: {type(e).__name__}: {e}", file=sys.stderr)
    return False


def enable_for_account(
    account_id: str, *, already_running: bool, spawn_timeout_s: float = 60.0
) -> int:

    exe = _EXE_PATHS.get(account_id)
    if exe is None or not Path(exe).is_file():
        print(f"ERROR: no terminal exe for {account_id} ({exe})", file=sys.stderr)
        return 2

    if not already_running:
        from sqlalchemy import create_engine

        from modules.credential_manager.module import CredentialManager
        from modules.terminal_manager.spawner import TerminalConfig, spawn_mt5
        from modules.terminal_manager.startup_config import StartupConfig, write_startup_config

        eng = create_engine(
            f"sqlite:///{REPO_ROOT / 'desk' / 'state' / 'dbs' / 'credentials.db'}", future=True
        )
        mgr = CredentialManager(engine=eng)
        login = int(mgr.get(f"{account_id}_mt5_login").decode())
        pw = mgr.get(f"{account_id}_mt5_password").decode()
        server = mgr.get(f"{account_id}_mt5_server").decode()
        cfg_path = REPO_ROOT / "desk" / "state" / f"_at_{account_id}.ini"
        write_startup_config(
            cfg_path, StartupConfig(experts_enable=True, login=login, password=pw, server=server)
        )
        print(f">> spawning {account_id} with login config ...")
        spawn_mt5(
            TerminalConfig(account_id=account_id, exe_path=Path(exe)),
            fork_wait_s=4.0,
            startup_config_path=cfg_path,
        )
        time.sleep(3)
        cfg_path.unlink(missing_ok=True)  # remove password-bearing file immediately

    print(f">> waiting for {account_id} to be connected (up to {spawn_timeout_s:.0f}s) ...")
    allowed = _wait_connected(exe, timeout_s=spawn_timeout_s)
    if allowed is None:
        print(f"ERROR: {account_id} did not connect (logged in?) within timeout", file=sys.stderr)
        return 1
    print(f">> connected. trade_allowed={allowed}")
    if allowed:
        print(f"[OK] {account_id}: AutoTrading already enabled (no-op)")
        return 0

    # toggle via Ctrl+E, verify, retry once
    for attempt in range(1, 4):
        print(f">> attempt {attempt}: sending Ctrl+E ...")
        if not _send_ctrl_e(exe):
            print("   could not reach main window", file=sys.stderr)
        time.sleep(2)
        after = _wait_connected(exe, timeout_s=10.0)
        if after:
            print(f"[OK] {account_id}: AutoTrading ENABLED via Ctrl+E (trade_allowed=True)")
            return 0
    print(f"ERROR: {account_id}: trade_allowed still False after retries", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="enable_autotrading", description=__doc__)
    p.add_argument("--account", required=True, help="account_id (e.g. ic_demo_5)")
    p.add_argument(
        "--already-running",
        action="store_true",
        help="skip spawn; the terminal is already up + logged in",
    )
    p.add_argument("--timeout", type=float, default=60.0)
    args = p.parse_args(argv)
    return enable_for_account(
        args.account, already_running=args.already_running, spawn_timeout_s=args.timeout
    )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
