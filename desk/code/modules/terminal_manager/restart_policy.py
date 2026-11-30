"""Auto-restart retry budget logic. Doctrine §16.4.

Per Stijn-confirmed defaults:
  - max 3 retries per window
  - 5s fixed delay between retries
  - reset retry counter after 1h of stable uptime
  - PID-Crashed = restartable; Code-Error = NIET restartable (handled
    upstream by winglet boundary catch in BaseWinglet)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass(frozen=True)
class RestartPolicy:
    max_retries: int = 3
    retry_delay_s: float = 5.0
    window_reset_s: float = 3600.0  # 1 hour stable uptime resets counter


@dataclass
class RestartTracker:
    """Per-account restart state. NOT thread-safe; caller serializes."""

    policy: RestartPolicy = field(default_factory=RestartPolicy)

    consecutive_crashes: int = 0
    last_crash_at: datetime | None = None
    last_spawn_at: datetime | None = None

    def record_spawn(self, ts: datetime | None = None) -> None:
        """Called every time MT5 (re)starts."""
        self.last_spawn_at = ts or datetime.now(tz=UTC)

    def record_crash(self, ts: datetime | None = None) -> Decision:
        """Called when MT5 PID is detected dead.

        Logic:
        1. If uptime since last spawn >= window_reset_s → reset counter
           (this was a "fresh problem", not part of an ongoing crash loop)
        2. Increment counter
        3. If counter > max_retries → STOP (CRITICAL alert, no restart)
        4. Else → RESTART_AFTER_DELAY
        """
        now = ts or datetime.now(tz=UTC)
        if (
            self.last_spawn_at is not None
            and (now - self.last_spawn_at).total_seconds() >= self.policy.window_reset_s
        ):
            # Crash after long stable run — fresh start
            self.consecutive_crashes = 0
        self.consecutive_crashes += 1
        self.last_crash_at = now

        if self.consecutive_crashes > self.policy.max_retries:
            return Decision(action=Action.STOP, retry_count=self.consecutive_crashes)
        return Decision(
            action=Action.RESTART_AFTER_DELAY,
            retry_count=self.consecutive_crashes,
            delay_s=self.policy.retry_delay_s,
        )

    def reset(self) -> None:
        """Manually reset (e.g. after operator clears CRITICAL alert)."""
        self.consecutive_crashes = 0


class Action:
    RESTART_AFTER_DELAY = "restart_after_delay"
    STOP = "stop"


@dataclass(frozen=True)
class Decision:
    action: str  # one of Action.*
    retry_count: int
    delay_s: float = 0.0
