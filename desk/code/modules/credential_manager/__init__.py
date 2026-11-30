"""credential-manager module — secure storage + retrieval.

Doctrine §13.4 (claude-cli-admin scope), §15.4 (DPAPI references).
"""

from .crisis_gate import DEFAULT_CRISIS_LOCK_PATH, CrisisGate
from .module import CredentialManager
from .winglet import CredentialManagerWinglet

__all__ = [
    "CrisisGate",
    "CredentialManager",
    "CredentialManagerWinglet",
    "DEFAULT_CRISIS_LOCK_PATH",
]
