"""notification-module — alert routing met severity-aware rate-limiting.

Doctrine §16.5.
"""

from .channel import (
    BusTelegramChannel,
    BusUIToastChannel,
    MockTelegramChannel,
    NotificationChannel,
    NotificationMessage,
    TelegramChannel,
    UIToastChannel,
)
from .module import NotificationModule
from .rate_limiter import WarnRateLimiter
from .winglet import NotificationModuleWinglet

__all__ = [
    "BusTelegramChannel",
    "BusUIToastChannel",
    "MockTelegramChannel",
    "NotificationChannel",
    "NotificationMessage",
    "NotificationModule",
    "NotificationModuleWinglet",
    "TelegramChannel",
    "UIToastChannel",
    "WarnRateLimiter",
]
