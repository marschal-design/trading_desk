"""WARN-tier rate limiter. Doctrine §16.5.

Per error_type: max 1 emission per 5 min window. Subsequent WARN
events of the same type within the window are aggregated into a
single "X warnings of type Y in last 5min" digest.

CRITICAL and CATASTROPHIC are NEVER rate-limited.
INFO is also not rate-limited (volume-control via heartbeat optimization
in logging-module instead).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass
class _WindowState:
    last_emitted_at: datetime
    aggregated_count: int = 0


class WarnRateLimiter:
    """Per-error_type sliding-window deduplicator.

    Usage:
      decision = limiter.evaluate("trade_reject", now)
      if decision.emit:
          # send the message; if decision.aggregated_count > 0,
          # append "+ X aggregated since last emission" to body
          ...
      else:
          # skip — let aggregator track for next window
          ...
    """

    def __init__(self, *, window: timedelta = timedelta(minutes=5)) -> None:
        self.window = window
        self._state: dict[str, _WindowState] = {}

    def evaluate(self, error_type: str, now: datetime | None = None) -> _Decision:
        now = now or datetime.now(tz=UTC)
        state = self._state.get(error_type)
        if state is None:
            self._state[error_type] = _WindowState(last_emitted_at=now)
            return _Decision(emit=True, aggregated_count=0)

        if now - state.last_emitted_at >= self.window:
            # Window expired — emit + reset
            count = state.aggregated_count
            state.last_emitted_at = now
            state.aggregated_count = 0
            return _Decision(emit=True, aggregated_count=count)

        # Within window — aggregate
        state.aggregated_count += 1
        return _Decision(emit=False, aggregated_count=state.aggregated_count)

    def reset(self) -> None:
        self._state.clear()


@dataclass(frozen=True)
class _Decision:
    emit: bool
    aggregated_count: int  # # of suppressed events since last emission
