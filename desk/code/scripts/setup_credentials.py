"""Interactive CLI to set up DPAPI-encrypted credentials.

Usage:
    cd desk/code
    .venv/Scripts/python.exe scripts/setup_credentials.py

Commands (interactive menu):
    1. Add MT5 account credentials (login + password)
    2. List stored credentials (NEVER shows values)
    3. Verify all credentials (decrypt round-trip + format checks)
    4. Revoke an account
    5. Add other secret (e.g. telegram_bot_token)
    6. Exit

Key naming convention:
    <account_id>_mt5_login       e.g. ic_demo_1_mt5_login
    <account_id>_mt5_password    e.g. ic_demo_1_mt5_password
    <other_name>                  e.g. telegram_bot_token

All values encrypted via DPAPI (Windows). Decryptable only on this
Windows user account on this machine. NO off-machine recovery.

The credentials.db file lives at desk/state/dbs/credentials.db.
Platform reads from same location at runtime.
"""

from __future__ import annotations

import contextlib
import getpass
import re
import sys
from pathlib import Path
from typing import Final

# Add code root to path so we can import modules
CODE_ROOT = Path(__file__).resolve().parent.parent
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from db.base import create_engine_for_db  # noqa: E402
from db.models.credentials import Credential  # noqa: E402  (registers model)
from db.schema import init_single_db  # noqa: E402
from modules.credential_manager.crisis_gate import CrisisGate  # noqa: E402
from modules.credential_manager.module import CredentialManager  # noqa: E402
from security.dpapi import is_windows  # noqa: E402

# ---------- Paths ----------

DESK_ROOT = Path(__file__).resolve().parents[3]  # …/desk-platform
STATE_DIR = DESK_ROOT / "desk" / "state"
DBS_DIR = STATE_DIR / "dbs"
CRISIS_LOCK_PATH = STATE_DIR / "crisis.lock"

CREDENTIALS_DB_PATH = DBS_DIR / "credentials.db"

# ---------- Forbidden / reserved ----------

ACCOUNT_ID_PATTERN: Final = re.compile(r"^[a-z0-9_]{2,32}$")
"""Lowercase ascii + digits + underscore, 2-32 chars. Prevents
accidental Unicode/whitespace in key names."""

OTHER_KEY_PATTERN: Final = re.compile(r"^[a-z0-9_]{2,64}$")


# ---------- Helpers ----------


def _ensure_db() -> None:
    DBS_DIR.mkdir(parents=True, exist_ok=True)
    init_single_db(DBS_DIR, "credentials")


def _get_manager() -> CredentialManager:
    engine = create_engine_for_db(CREDENTIALS_DB_PATH)
    gate = CrisisGate(lock_path=CRISIS_LOCK_PATH)
    if gate.is_locked():
        print(
            "\n[WARN]  WARNING: crisis.lock is currently active.\n"
            "    Storing credentials is allowed during crisis (only GET is blocked),\n"
            "    but you may want to clear the lock first if this is unexpected.\n"
            f"    Lockfile: {CRISIS_LOCK_PATH}\n"
        )
    # On Windows we use real DPAPI; on other OS the dev shim (refused by default
    # in security.dpapi unless allow_dev_shim=True). Setup is Windows-only in
    # production; for non-Windows dev we explicitly enable the shim with a warning.
    allow_shim = not is_windows()
    if allow_shim:
        print(
            "\n[WARN]  WARNING: not running on Windows. Using insecure XOR dev shim.\n"
            "    DO NOT enter real production credentials in this environment.\n"
        )
    return CredentialManager(engine=engine, crisis_gate=gate, allow_dev_shim=allow_shim)


def _prompt(label: str, *, allow_empty: bool = False) -> str:
    while True:
        val = input(f"{label}: ").strip()
        if val or allow_empty:
            return val
        print("  (empty input not allowed)")


def _prompt_password(label: str = "Password") -> str:
    while True:
        val = getpass.getpass(f"{label} (hidden): ")
        if val:
            return val
        print("  (empty password not allowed)")


def _validate_account_id(account_id: str) -> bool:
    if not ACCOUNT_ID_PATTERN.match(account_id):
        print(
            f"  [FAIL] Invalid account_id {account_id!r}. Must match [a-z0-9_]{{2,32}} "
            "(lowercase, digits, underscore)."
        )
        return False
    return True


def _validate_login_numeric(login: str) -> bool:
    if not login.isdigit():
        print(f"  [FAIL] MT5 login must be all digits, got {login!r}.")
        return False
    if len(login) < 4 or len(login) > 12:
        print(f"  [FAIL] MT5 login length unusual ({len(login)} digits). Expected 4-12.")
        return False
    return True


# ---------- Commands ----------


def cmd_add_mt5(manager: CredentialManager) -> None:
    print("\n--- Add MT5 account credentials ---")
    print("Examples of account_id: ic_demo_1, ic_demo_2, ic_live_test_1, ftmo_main")
    while True:
        account_id = _prompt("account_id").lower()
        if _validate_account_id(account_id):
            break

    login = _prompt("MT5 login (account number)")
    if not _validate_login_numeric(login):
        again = _prompt("Continue anyway? (y/n)").lower()
        if again != "y":
            return

    password = _prompt_password("MT5 password")
    confirm = _prompt_password("Confirm password")
    if password != confirm:
        print("  [FAIL] Passwords don't match - aborted.")
        return

    server = _prompt(
        "MT5 server (default: mt5-demo.icmarkets.com - press Enter to accept)",
        allow_empty=True,
    )
    if not server:
        server = "mt5-demo.icmarkets.com"

    # Store as 3 separate credentials
    keys_stored: list[str] = []
    try:
        manager.store(f"{account_id}_mt5_login", login.encode("utf-8"))
        keys_stored.append(f"{account_id}_mt5_login")

        manager.store(f"{account_id}_mt5_password", password.encode("utf-8"))
        keys_stored.append(f"{account_id}_mt5_password")

        manager.store(f"{account_id}_mt5_server", server.encode("utf-8"))
        keys_stored.append(f"{account_id}_mt5_server")
    except Exception as e:
        print(f"  [FAIL] Storage failed: {e}")
        # Roll back partial - revoke whatever we wrote
        for k in keys_stored:
            with contextlib.suppress(Exception):
                manager.revoke(k)
        return

    # Verify by decrypting each
    print("\n  [OK] Stored. Verifying round-trip...")
    try:
        assert manager.get(f"{account_id}_mt5_login") == login.encode("utf-8")
        assert manager.get(f"{account_id}_mt5_password") == password.encode("utf-8")
        assert manager.get(f"{account_id}_mt5_server") == server.encode("utf-8")
    except Exception as e:
        print(f"  [FAIL] Verification FAILED: {e}")
        return
    print(f"  [OK] Verified. {account_id} credentials encrypted + stored.")


def cmd_add_other(manager: CredentialManager) -> None:
    print("\n--- Add other secret (e.g. telegram_bot_token) ---")
    while True:
        key_name = _prompt("key name").lower()
        if not OTHER_KEY_PATTERN.match(key_name):
            print(f"  [FAIL] Invalid key name {key_name!r}. Must match [a-z0-9_]{{2,64}}.")
            continue
        if key_name.startswith("claude_"):
            print(
                "  [FAIL] Forbidden: keys starting with 'claude_' are not allowed.\n"
                "    Doctrine: CLI-path stores no Claude credentials. "
                "Use `claude /login` instead."
            )
            continue
        break

    value = _prompt_password("value (hidden)")
    confirm = _prompt_password("confirm value")
    if value != confirm:
        print("  [FAIL] Values don't match - aborted.")
        return

    try:
        manager.store(key_name, value.encode("utf-8"))
    except Exception as e:
        print(f"  [FAIL] Storage failed: {e}")
        return

    try:
        assert manager.get(key_name) == value.encode("utf-8")
    except Exception as e:
        print(f"  [FAIL] Verification FAILED: {e}")
        return
    print(f"  [OK] Verified. {key_name} encrypted + stored.")


def cmd_list(manager: CredentialManager) -> None:
    print("\n--- Stored credentials ---")
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    with Session(manager.engine) as s:
        rows = list(
            s.scalars(select(Credential).order_by(Credential.key_name, Credential.credential_id))
        )

    if not rows:
        print("  (no credentials stored)")
        return

    # Group active vs others
    active = [r for r in rows if r.status == "active"]
    other = [r for r in rows if r.status != "active"]
    print(f"  Active credentials ({len(active)}):")
    for r in active:
        size = len(r.encrypted_blob)
        last = r.last_used.isoformat()[:19] if r.last_used else "never"
        print(
            f"    - {r.key_name:40s}  blob={size:5d}B  "
            f"created={r.created_at.isoformat()[:19]}  last_used={last}"
        )
    if other:
        print(f"\n  Revoked/pending ({len(other)}):")
        for r in other:
            print(f"    - {r.key_name:40s}  status={r.status}")


def cmd_verify_all(manager: CredentialManager) -> None:
    print("\n--- Verifying all stored credentials (decrypt round-trip) ---")
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    with Session(manager.engine) as s:
        rows = list(
            s.scalars(
                select(Credential)
                .where(Credential.status == "active")
                .order_by(Credential.key_name)
            )
        )
    if not rows:
        print("  (nothing to verify)")
        return

    failures = 0
    for r in rows:
        try:
            value = manager.get(r.key_name)
            ok = isinstance(value, bytes) and len(value) > 0
            mark = "[OK]" if ok else "[FAIL]"
            print(f"  {mark} {r.key_name:40s}  decrypted {len(value)}B")
            if not ok:
                failures += 1
        except Exception as e:
            print(f"  [FAIL] {r.key_name:40s}  FAILED: {e}")
            failures += 1
    if failures == 0:
        print(f"\n  [OK] All {len(rows)} credentials verified.")
    else:
        print(f"\n  [FAIL] {failures} of {len(rows)} verifications FAILED.")


def cmd_revoke(manager: CredentialManager) -> None:
    print("\n--- Revoke account credentials ---")
    print("Revokes ALL keys matching <account_id>_mt5_* (login + password + server).")
    account_id = _prompt("account_id to revoke").lower()
    if not _validate_account_id(account_id):
        return
    confirm = _prompt("Type the account_id again to confirm revocation").lower()
    if confirm != account_id:
        print("  [FAIL] Mismatch - aborted.")
        return

    revoked = 0
    for suffix in ("_mt5_login", "_mt5_password", "_mt5_server"):
        try:
            n = manager.revoke(f"{account_id}{suffix}")
            revoked += n
        except Exception as e:
            print(f"  [FAIL] Revoke {account_id}{suffix} failed: {e}")
    print(f"  [OK] Revoked {revoked} rows for {account_id}.")


# ---------- Main loop ----------


def main() -> int:
    print("=" * 60)
    print("  desk-platform - credential setup")
    print("=" * 60)
    print(f"  Database: {CREDENTIALS_DB_PATH}")
    print(f"  Platform: {'Windows DPAPI' if is_windows() else 'NON-WINDOWS DEV SHIM'}")
    print()

    _ensure_db()
    manager = _get_manager()

    while True:
        print("\n" + "-" * 60)
        print("Menu:")
        print("  1) Add MT5 account credentials (login + password + server)")
        print("  2) List stored credentials (no values shown)")
        print("  3) Verify all credentials (decrypt round-trip)")
        print("  4) Revoke an account")
        print("  5) Add other secret (e.g. telegram_bot_token)")
        print("  6) Exit")
        try:
            choice = input("\nChoice [1-6]: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nBye.")
            return 0

        if choice == "1":
            cmd_add_mt5(manager)
        elif choice == "2":
            cmd_list(manager)
        elif choice == "3":
            cmd_verify_all(manager)
        elif choice == "4":
            cmd_revoke(manager)
        elif choice == "5":
            cmd_add_other(manager)
        elif choice in ("6", "q", "exit", "quit"):
            print("\n  [OK] Done. Credentials are encrypted at rest in:")
            print(f"      {CREDENTIALS_DB_PATH}")
            print("    Decryption is bound to this Windows user + machine.")
            return 0
        else:
            print(f"  [FAIL] Invalid choice {choice!r}.")


if __name__ == "__main__":
    sys.exit(main())
