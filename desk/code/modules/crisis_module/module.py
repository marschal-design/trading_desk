"""CrisisModule — emergency kill switch. Doctrine MODULES.md + §13.

Module logic; bus interface in winglet.py.

Trigger sources:
  1. Auto: DD threshold breach — enforced by PropDemoManager gate
     (`dd_daily_breach` / `dd_total_breach` block new entries at the
     BusAccountHandle gate_check). This module is NOT the DD enforcer;
     it is the emergency kill switch (lockfile + force-close).
  2. Auto: System health failure (calendar offline >3min, DB write fail)
  3. Manual: user via UI dual-confirm or Telegram /kill_all confirm

On trigger:
  - mode_closes_positions → publish terminal.force_close_all (Phase 3)
  - mode_writes_lockfile → write crisis.lock (persistent block)
  - publish crisis.activated event (notification-module routes
    CRITICAL severity to Telegram + UI)
  - audit entry via logs.audit topic
"""

from __future__ import annotations

import logging
from pathlib import Path

from .lockfile import CrisisLockfile
from .modes import CrisisMode, mode_closes_positions, mode_writes_lockfile

_log = logging.getLogger(__name__)


# Default crisis.lock location — must match credential-manager's default
# so the gate sees what we write. Override via CrisisModule init.
DESK_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CRISIS_LOCK_PATH = DESK_ROOT / "state" / "crisis.lock"


class CrisisActivation:
    """Result of activate(). Caller (winglet) uses to know what side
    effects to publish on the bus.
    """

    __slots__ = ("mode", "lockfile_written", "force_close_required", "reason")

    def __init__(
        self,
        *,
        mode: CrisisMode,
        lockfile_written: bool,
        force_close_required: bool,
        reason: str,
    ) -> None:
        self.mode = mode
        self.lockfile_written = lockfile_written
        self.force_close_required = force_close_required
        self.reason = reason


class CrisisModule:
    """File + state operations for crisis activation/clearance.

    Stateless w.r.t. process restart (status comes from lockfile presence).
    """

    def __init__(self, lock_path: Path = DEFAULT_CRISIS_LOCK_PATH) -> None:
        self.lockfile = CrisisLockfile(lock_path)

    def is_active(self) -> bool:
        return self.lockfile.exists()

    def activate(self, *, mode: CrisisMode, reason: str) -> CrisisActivation:
        """Write the lockfile if mode requires + return what other side
        effects the caller needs to publish.

        Idempotent: calling activate() twice with kick_credentials is fine
        (overwrites lockfile with newer timestamp/reason).
        """
        if mode_writes_lockfile(mode):
            self.lockfile.write(mode=mode, reason=reason)
            written = True
        else:
            written = False
        return CrisisActivation(
            mode=mode,
            lockfile_written=written,
            force_close_required=mode_closes_positions(mode),
            reason=reason,
        )

    def clear(self) -> dict | None:
        """Remove the lockfile. Caller must have verified dual-confirm.

        Returns the lockfile metadata that was cleared (for audit), or
        None if there was nothing to clear.
        """
        if not self.lockfile.exists():
            return None
        meta = self.lockfile.read_metadata()
        self.lockfile.clear()
        return meta
