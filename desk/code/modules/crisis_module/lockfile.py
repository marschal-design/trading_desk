"""crisis.lock writer. Persistent flag for dead-man's-switch.

The file's existence is the signal. Content (if any) is timestamp +
mode for forensics, but absence/presence is the binary state.

credential-manager.crisis_gate.CrisisGate is the reader side.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from .modes import CrisisMode


class CrisisLockfile:
    """File-based dead-man's-switch flag."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)

    def write(self, *, mode: CrisisMode, reason: str) -> None:
        """Create the lockfile with forensic content."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ts_utc": datetime.now(tz=UTC).isoformat(),
            "mode": mode.value,
            "reason": reason,
        }
        # Write atomically: tmp + rename
        tmp = self.lock_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(self.lock_path)

    def exists(self) -> bool:
        return self.lock_path.exists()

    def clear(self) -> None:
        """Remove the lockfile. Caller must verify dual-confirm authorization."""
        if self.lock_path.exists():
            self.lock_path.unlink()

    def read_metadata(self) -> dict | None:
        """Return forensic metadata if lock exists, else None."""
        if not self.lock_path.exists():
            return None
        try:
            return json.loads(self.lock_path.read_text())
        except (json.JSONDecodeError, OSError):
            return {"ts_utc": "unknown", "mode": "unknown", "reason": "unparseable lockfile"}
