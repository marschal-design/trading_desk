"""Crisis-module 3 modes. Doctrine §13 dead-man's-switch + MODULES.md.

  kill_all          → close positions on all accounts, modules pause
  kick_credentials  → log out terminals + write crisis.lock
                      (credential-manager will refuse future requests)
  nuclear           → kill_all + kick_credentials (worst case)

For Phase 2 we implement the writer side. Force-close coordination
via terminal-manager (Phase 3) goes through bus topic. Module restart
robustness (winglet-side) is covered by credential-manager already
checking crisis.lock on every get.
"""

from __future__ import annotations

from enum import StrEnum


class CrisisMode(StrEnum):
    KILL_ALL = "kill_all"
    KICK_CREDENTIALS = "kick_credentials"
    NUCLEAR = "nuclear"


def mode_writes_lockfile(mode: CrisisMode) -> bool:
    """Whether this mode triggers crisis.lock write (= permanent block)."""
    return mode in (CrisisMode.KICK_CREDENTIALS, CrisisMode.NUCLEAR)


def mode_closes_positions(mode: CrisisMode) -> bool:
    """Whether this mode coordinates trade close via terminal-manager."""
    return mode in (CrisisMode.KILL_ALL, CrisisMode.NUCLEAR)
