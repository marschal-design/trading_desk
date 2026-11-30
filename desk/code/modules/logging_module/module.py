"""LoggingModule — combines event + audit writers behind one API.

This is the module logic; the winglet (winglet.py) wraps it for bus
exposure. Tests can use this class directly without the bus.
"""

from __future__ import annotations

from sqlalchemy import Engine

from .audit_writer import AuditWriter
from .event_writer import EventWriter


class LoggingModule:
    """Module facade. EventWriter for INFO/WARN/CRITICAL events; AuditWriter
    for hash-chained safety-relevant entries.
    """

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.events = EventWriter(engine)
        self.audit = AuditWriter(engine)
