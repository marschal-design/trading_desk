"""news-importer module — FTMO economic calendar integration.

Doctrine §15.6 (compliance), §16.4 (circuit breaker on health).
"""

from .event_store import EventStore
from .manual_overrides import (
    DEFAULT_OVERRIDE_PATH,
    IgnoredEvent,
    ManualOverrides,
    load_overrides,
)
from .poller import (
    DEFAULT_FAILURE_THRESHOLD,
    DEFAULT_LOOKAHEAD_DAYS,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_POLL_INTERVAL_S,
    NewsPoller,
)
from .restriction_check import (
    DEFAULT_LOOKAHEAD,
    DEFAULT_LOOKBACK,
    RestrictionChecker,
    RestrictionResult,
)
from .winglet import NewsImporterWinglet

__all__ = [
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_LOOKAHEAD",
    "DEFAULT_LOOKAHEAD_DAYS",
    "DEFAULT_LOOKBACK",
    "DEFAULT_LOOKBACK_DAYS",
    "DEFAULT_OVERRIDE_PATH",
    "DEFAULT_POLL_INTERVAL_S",
    "EventStore",
    "IgnoredEvent",
    "ManualOverrides",
    "NewsImporterWinglet",
    "NewsPoller",
    "RestrictionChecker",
    "RestrictionResult",
    "load_overrides",
]
