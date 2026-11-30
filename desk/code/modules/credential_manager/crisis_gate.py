"""Crisis-lock gate. Doctrine §13 dead-man's-switch.

If `crisis.lock` file exists on disk, every credential request returns
DENIED. The file is created by crisis-module on emergency events
(`kill_all`, `kick_credentials`, `nuclear`) and persisted across module
restarts so a winglet that boots after a crisis cannot act.

Cleared by user via dual-confirm UI flow OR direct file deletion (debug
escape — used during recovery testing).
"""

from __future__ import annotations

from pathlib import Path

# desk/ — resolved once so a default lock path never depends on the cwd. A relative
# default meant a gate and the writer could disagree about where the lock lives
# depending on which entry point started the process (audit L5).
DESK_ROOT = Path(__file__).resolve().parents[3]

# Default path. Override via CredentialManager init for tests.
DEFAULT_CRISIS_LOCK_PATH = DESK_ROOT / "state" / "crisis.lock"


class CrisisGate:
    """Tiny wrapper around a file presence check.

    Why a class (vs free function): future-proofing. We may want to
    cache the result with a short TTL or add audit on every check;
    encapsulating it here makes that change one place.
    """

    def __init__(self, lock_path: Path = DEFAULT_CRISIS_LOCK_PATH) -> None:
        self.lock_path = Path(lock_path)

    def is_locked(self) -> bool:
        """True iff crisis.lock exists. Read fresh from disk every call —
        we never cache, so a winglet restart immediately sees the lock.
        """
        return self.lock_path.exists()

    def lock_for_test(self) -> None:
        """Test helper: create the lock file."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.touch()

    def unlock_for_test(self) -> None:
        """Test helper: remove the lock file if present."""
        if self.lock_path.exists():
            self.lock_path.unlink()
