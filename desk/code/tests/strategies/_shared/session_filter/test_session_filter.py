"""Tests for strategies._shared.session_filter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.session_filter import current_session, is_in_session


class TestIsInSession:
    def test_asia(self) -> None:
        ts = datetime(2026, 5, 18, 3, 0, tzinfo=UTC)
        assert is_in_session(ts, "asia") is True
        assert is_in_session(ts, "london") is False

    def test_london(self) -> None:
        ts = datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
        assert is_in_session(ts, "london") is True
        assert is_in_session(ts, "ny") is False

    def test_ny(self) -> None:
        ts = datetime(2026, 5, 18, 18, 0, tzinfo=UTC)
        assert is_in_session(ts, "ny") is True

    def test_sydney_wraps_midnight(self) -> None:
        # 22:00 UTC = within sydney session (21:00-06:00)
        assert is_in_session(datetime(2026, 5, 18, 22, 0, tzinfo=UTC), "sydney") is True
        # 02:00 UTC = also within sydney (wrap)
        assert is_in_session(datetime(2026, 5, 18, 2, 0, tzinfo=UTC), "sydney") is True
        # 10:00 UTC = NOT in sydney
        assert is_in_session(datetime(2026, 5, 18, 10, 0, tzinfo=UTC), "sydney") is False

    def test_london_ny_overlap(self) -> None:
        # 14:00 UTC = both london AND ny
        ts = datetime(2026, 5, 18, 14, 0, tzinfo=UTC)
        assert is_in_session(ts, "london") is True
        assert is_in_session(ts, "ny") is True

    def test_naive_raises(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            is_in_session(datetime(2026, 5, 18, 10, 0), "london")

    def test_unknown_session_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown session"):
            is_in_session(datetime(2026, 5, 18, 10, 0, tzinfo=UTC), "mars")


class TestCurrentSession:
    def test_ny_wins_over_london_overlap(self) -> None:
        ts = datetime(2026, 5, 18, 14, 0, tzinfo=UTC)
        assert current_session(ts) == "ny"

    def test_london_only(self) -> None:
        ts = datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
        assert current_session(ts) == "london"

    def test_asia_still_active_at_0630_utc(self) -> None:
        """At 06:30 UTC sydney has closed (21:00-06:00) and london hasn't
        opened yet (07:00-16:00), but asia is still active (00:00-08:00) —
        so current_session returns asia. There is no "no session" gap
        between sydney + asia in our window config.
        """
        ts = datetime(2026, 5, 18, 6, 30, tzinfo=UTC)
        assert current_session(ts) == "asia"
