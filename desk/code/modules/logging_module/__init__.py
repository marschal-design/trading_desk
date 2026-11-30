"""logging-module — central event + audit log.

Doctrine LOGDESIGN.md + §13.3 (audit hash chain).
"""

from .audit_writer import AuditWriter
from .event_writer import EventWriter
from .module import LoggingModule
from .winglet import LoggingModuleWinglet

__all__ = [
    "AuditWriter",
    "EventWriter",
    "LoggingModule",
    "LoggingModuleWinglet",
]
