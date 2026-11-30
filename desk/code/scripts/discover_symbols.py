"""Discover broker-specific symbol naming via MT5 + update SymbolCatalog.

Usage:
    cd desk/code
    .venv/Scripts/python.exe scripts/discover_symbols.py [--account ic_demo_1]

Steps:
  1. Read MT5 credentials for given account from credentials.db (DPAPI)
  2. Spawn MT5 portable terminal for that account
  3. mt5.initialize() + mt5.login()
  4. mt5.symbols_get() → enumerate broker symbols
  5. For each broker symbol: try to match against FTMO catalog by:
     - Exact canonical name (e.g. "AUDUSD" matches both)
     - Strip suffix (e.g. "AUDUSD.r" → "AUDUSD")
     - Match cleanSymbol case-insensitively
  6. For each match: catalog.update_broker_name(canonical, broker_id, broker_name)
  7. Print summary: matched / unmatched / total

Result: analytics.db.tradable_symbols rows have broker_names_json
populated for the given broker_id (== account_id prefix without "_N").

This is a one-shot script — run once per broker (e.g. once for IC Markets
demo, once for IC Markets live, once for FTMO live). NOT part of the
runtime platform — terminal-manager itself just lifecycles processes.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from db.base import create_engine_for_db  # noqa: E402
from db.schema import init_single_db  # noqa: E402
from modules.credential_manager.crisis_gate import CrisisGate  # noqa: E402
from modules.credential_manager.module import CredentialManager  # noqa: E402
from modules.symbol_catalog.catalog import SymbolCatalog  # noqa: E402
from modules.symbol_catalog.ftmo_client import FTMOClient  # noqa: E402
from modules.terminal_manager.terminal_paths import TERMINAL_EXE_PATHS  # noqa: E402

DESK_ROOT = Path(__file__).resolve().parents[3]
STATE_DIR = DESK_ROOT / "desk" / "state"
DBS_DIR = STATE_DIR / "dbs"
CRISIS_LOCK_PATH = STATE_DIR / "crisis.lock"

CREDENTIALS_DB_PATH = DBS_DIR / "credentials.db"
ANALYTICS_DB_PATH = DBS_DIR / "analytics.db"

# Default IC Markets terminal exe paths — canonical mapping from terminal_paths.py
# (single source of truth; do NOT duplicate here).
DEFAULT_EXE_PATHS = {account_id: Path(exe) for account_id, exe in TERMINAL_EXE_PATHS.items()}


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover MT5 broker symbols")
    parser.add_argument(
        "--account",
        default="ic_demo_1",
        help="account_id matching credentials.db keys (default: ic_demo_1)",
    )
    parser.add_argument(
        "--broker-id",
        default="ic_markets",
        help="broker_id to associate discovered names with (default: ic_markets)",
    )
    parser.add_argument(
        "--refresh-ftmo",
        action="store_true",
        help="Also refresh /symbols catalog from FTMO before matching",
    )
    args = parser.parse_args()

    print(f"Account: {args.account}")
    print(f"Broker ID: {args.broker_id}")

    # Load credentials
    DBS_DIR.mkdir(parents=True, exist_ok=True)
    init_single_db(DBS_DIR, "credentials")
    init_single_db(DBS_DIR, "analytics")

    cred_engine = create_engine_for_db(CREDENTIALS_DB_PATH)
    gate = CrisisGate(lock_path=CRISIS_LOCK_PATH)
    if gate.is_locked():
        print("[FAIL] crisis.lock active — clear it first")
        return 1

    cm = CredentialManager(engine=cred_engine, crisis_gate=gate)
    try:
        login_bytes = cm.get(f"{args.account}_mt5_login")
        password_bytes = cm.get(f"{args.account}_mt5_password")
        server_bytes = cm.get(f"{args.account}_mt5_server")
    except KeyError as e:
        print(f"[FAIL] credentials missing: {e}")
        print("Run scripts/setup_credentials.py first.")
        return 1

    login = int(login_bytes.decode("utf-8"))
    password = password_bytes.decode("utf-8")
    server = server_bytes.decode("utf-8")

    print(f"Login: {login}, Server: {server}")

    # Locate exe
    exe_path = DEFAULT_EXE_PATHS.get(args.account)
    if exe_path is None:
        print(f"[FAIL] no default exe path for {args.account}")
        return 1
    if not exe_path.exists():
        print(f"[FAIL] exe not found: {exe_path}")
        return 1

    # Refresh FTMO catalog first if requested
    analytics_engine = create_engine_for_db(ANALYTICS_DB_PATH)
    catalog = SymbolCatalog(analytics_engine)

    if args.refresh_ftmo:
        print("\nRefreshing FTMO /symbols catalog...")
        import asyncio

        client = FTMOClient()
        ftmo_symbols = asyncio.run(client.fetch_symbols())
        n_changed = catalog.upsert_from_ftmo(ftmo_symbols)
        print(f"  FTMO catalog: {len(ftmo_symbols)} total, {n_changed} new/updated")

    catalog.load()
    if not catalog.all():
        print("[FAIL] FTMO catalog is empty — re-run with --refresh-ftmo")
        return 1
    print(f"FTMO catalog loaded: {len(catalog.all())} symbols")

    # Connect to MT5
    print("\nConnecting to MT5...")
    try:
        import MetaTrader5 as mt5
    except ImportError:
        print("[FAIL] MetaTrader5 package not installed.")
        return 1

    if not mt5.initialize(
        path=str(exe_path),
        login=login,
        password=password,
        server=server,
        portable=True,
        timeout=30000,
    ):
        err = mt5.last_error()
        print(f"[FAIL] mt5.initialize: {err}")
        return 1
    print(f"  Connected. Terminal info: {mt5.terminal_info()}")
    print(f"  Account info: {mt5.account_info()}")

    # Enumerate broker symbols
    print("\nFetching broker symbols...")
    broker_symbols = mt5.symbols_get()
    if broker_symbols is None:
        print(f"[FAIL] symbols_get returned None: {mt5.last_error()}")
        mt5.shutdown()
        return 1

    print(f"  Broker exposes {len(broker_symbols)} symbols")

    # Match + update
    matched: list[tuple[str, str]] = []  # (canonical, broker_name)
    unmatched: list[str] = []

    for bs in broker_symbols:
        broker_name = bs.name
        # Strategy: try exact canonical match first, then strip common suffixes
        candidates = [
            broker_name,  # exact
            broker_name.split(".")[0],  # strip ".r", ".cash" etc.
            broker_name.upper(),
            broker_name.upper().split(".")[0],
        ]
        match_canonical: str | None = None
        for cand in candidates:
            sym = catalog.get(cand)
            if sym is not None:
                match_canonical = sym.canonical
                break
        if match_canonical:
            matched.append((match_canonical, broker_name))
        else:
            unmatched.append(broker_name)

    print(f"\nMatched: {len(matched)}, Unmatched: {len(unmatched)}")

    # Persist matches
    n_updated = 0
    for canonical, broker_name in matched:
        if catalog.update_broker_name(
            canonical=canonical, broker_id=args.broker_id, broker_name=broker_name
        ):
            n_updated += 1
    print(f"  Stored {n_updated} broker name mappings (others unchanged)")

    # Show sample of matches + unmatched for diagnostics
    print("\n=== Sample matches (first 10) ===")
    for canonical, broker_name in matched[:10]:
        suffix = " (suffix differs)" if canonical != broker_name else ""
        print(f"  {canonical:12s} → {broker_name}{suffix}")

    if unmatched:
        print(f"\n=== Sample unmatched (first 20 of {len(unmatched)}) ===")
        for n in unmatched[:20]:
            print(f"  {n}")
        print(
            "\nNote: unmatched are symbols on the broker that aren't in FTMO catalog "
            "(typically broker-specific extras, exotic pairs, or non-tradable test symbols)."
        )

    mt5.shutdown()
    print("\n[OK] Discovery complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
