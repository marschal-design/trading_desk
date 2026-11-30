"""SQLAlchemy declarative models per database. Doctrine DATABASE.md.

Importing this package registers all model classes against their
respective Base.metadata, which is required for create_all() and
Alembic autogenerate to discover them.
"""

from .analytics import (
    AccountStateSnapshot,
    ApprovedStrategy,
    AuditFinding,
    DailyAccountSummary,
    MarginRejection,
    NewsDispatchEvent,
    QuoteAggregate,
    SpreadRejection,
    TradableSymbol,
)
from .cache import ClaudeConsultCache, PortfolioSimRun
from .credentials import Credential
from .journals import Leg, PendingOrder, Position, Trade
from .logs import AuditLogEntry, EconomicEvent, LogEvent
from .platform import (
    Account,
    Instance,
    InstanceOverride,
    Strategy,
    SystemState,
)

__all__ = [
    "Account",
    "AccountStateSnapshot",
    "ApprovedStrategy",
    "AuditFinding",
    "AuditLogEntry",
    "ClaudeConsultCache",
    "Credential",
    "DailyAccountSummary",
    "EconomicEvent",
    "Instance",
    "InstanceOverride",
    "Leg",
    "LogEvent",
    "MarginRejection",
    "NewsDispatchEvent",
    "PendingOrder",
    "PortfolioSimRun",
    "Position",
    "QuoteAggregate",
    "SpreadRejection",
    "Strategy",
    "SystemState",
    "TradableSymbol",
    "Trade",
    "TradableSymbol",
]
