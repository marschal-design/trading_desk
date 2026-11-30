"""crisis-module — emergency kill switch + dead-man's-switch writer.

Doctrine MODULES.md (crisis-module spec) + §13 (dead-man's-switch).
"""

from .lockfile import CrisisLockfile
from .modes import CrisisMode, mode_closes_positions, mode_writes_lockfile
from .module import DEFAULT_CRISIS_LOCK_PATH, CrisisActivation, CrisisModule
from .winglet import CrisisModuleWinglet

__all__ = [
    "DEFAULT_CRISIS_LOCK_PATH",
    "CrisisActivation",
    "CrisisLockfile",
    "CrisisMode",
    "CrisisModule",
    "CrisisModuleWinglet",
    "mode_closes_positions",
    "mode_writes_lockfile",
]
