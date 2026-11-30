"""terminal-manager — MT5 process lifecycle.

Doctrine MODULES.md: spawn + lifecycle van MT5 terminal processes
(één per trading account). Strategy winglets bezitten de MT5 API
connecties; terminal-manager bezit alleen de OS processen.
"""

from .module import TerminalManager, TerminalState, discover_default_terminal_paths
from .monitor import get_proc_info, is_pid_alive, is_proc_alive
from .restart_policy import Action, Decision, RestartPolicy, RestartTracker
from .spawner import SpawnError, TerminalConfig, spawn_mt5, terminate_mt5
from .winglet import TerminalManagerWinglet

__all__ = [
    "Action",
    "Decision",
    "RestartPolicy",
    "RestartTracker",
    "SpawnError",
    "TerminalConfig",
    "TerminalManager",
    "TerminalManagerWinglet",
    "TerminalState",
    "discover_default_terminal_paths",
    "get_proc_info",
    "is_pid_alive",
    "is_proc_alive",
    "spawn_mt5",
    "terminate_mt5",
]
