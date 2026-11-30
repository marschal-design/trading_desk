"""Shared winglet infrastructure. Used by every platform module.

A "winglet" is the sub-process that hosts a module on the WebSocket bus.
Modules implement their own logic; the winglet handles lifecycle (start/
stop), bus connection, heartbeat publishing, error catching at boundary,
and crisis-lock awareness.

Each module's `winglet.py` subclasses `BaseWinglet` and implements the
required hooks (on_start, on_stop, on_message). The winglet is then
spawned via `runtime.spawn_winglet(<WingletClass>)`.
"""

from .base import BaseWinglet, WingletState

__all__ = [
    "BaseWinglet",
    "WingletState",
]
