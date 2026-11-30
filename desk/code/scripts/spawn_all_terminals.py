"""spawn_all_terminals — launch all 8 portable MT5 terminals (process-level).

Cold-boot helper: starts every configured terminal in portable mode so they are
running + logged in for the demo execution subprocesses to attach to. This is the
successor to the old `spawn_mt5_all.bat` (which hardcoded 4 D:\\ paths).

NOTE: this only SPAWNS the terminals. To also log in + enable AutoTrading, run
`python -m scripts.enable_autotrading --account <id>` per account (it does the
whole chain: spawn → auto-login → Ctrl+E AutoTrading).

Usage:
    python -m scripts.spawn_all_terminals [--accounts ic_demo_1 ic_demo_2 ...]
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
from modules.terminal_manager.spawner import TerminalConfig, spawn_mt5  # noqa: E402
from modules.terminal_manager.terminal_paths import ACCOUNT_IDS, terminal_exe_path  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--accounts",
        nargs="*",
        default=list(ACCOUNT_IDS),
        help="account_ids to spawn (default: all 8)",
    )
    parser.add_argument("--delay-s", type=float, default=3.0, help="pause between spawns")
    args = parser.parse_args(argv)

    launched = 0
    for account_id in args.accounts:
        if account_id not in ACCOUNT_IDS:
            print(f"[skip] unknown account_id {account_id!r}", file=sys.stderr)
            continue
        exe = terminal_exe_path(account_id)
        if not exe.is_file():
            print(f"[skip] {account_id}: no terminal at {exe}", file=sys.stderr)
            continue
        print(f">> spawning {account_id} ...")
        spawn_mt5(TerminalConfig(account_id=account_id, exe_path=exe), fork_wait_s=4.0)
        launched += 1
        time.sleep(args.delay_s)

    print(f"\nLaunched {launched} terminal(s).")
    print("Log in + AutoTrading via: python -m scripts.enable_autotrading --account <id>")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
