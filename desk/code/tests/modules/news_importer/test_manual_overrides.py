"""Tests for manual_overrides JSON loader."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from modules.news_importer.manual_overrides import (
    ManualOverrides,
    load_overrides,
)


def test_missing_file_returns_empty(tmp_path: Path) -> None:
    res = load_overrides(tmp_path / "nonexistent.json")
    assert isinstance(res, ManualOverrides)
    assert res.verified_events == []
    assert res.ignored_events == []


def test_load_verified_events(tmp_path: Path) -> None:
    f = tmp_path / "ov.json"
    f.write_text(
        json.dumps(
            {
                "verified_events": [
                    {
                        "title": "FOMC Press Conference",
                        "ts_utc": "2026-03-18T18:00:00Z",
                        "instrument_raw": "USD + US Indices + XAUUSD + DXY",
                        "impact": "high",
                        "restriction": True,
                        "event_type": "normal",
                    }
                ]
            }
        )
    )
    res = load_overrides(f)
    assert len(res.verified_events) == 1
    ev = res.verified_events[0]
    assert ev.title == "FOMC Press Conference"
    assert ev.restriction is True


def test_load_ignored_events(tmp_path: Path) -> None:
    f = tmp_path / "ov.json"
    f.write_text(
        json.dumps(
            {
                "ignored_events": [
                    {
                        "title": "False Positive",
                        "ts_utc": "2026-04-15T14:30:00Z",
                        "reason": "manually verified",
                    }
                ]
            }
        )
    )
    res = load_overrides(f)
    assert len(res.ignored_events) == 1
    assert res.ignored_events[0].title == "False Positive"
    assert res.ignored_events[0].reason == "manually verified"


def test_is_ignored_check(tmp_path: Path) -> None:
    f = tmp_path / "ov.json"
    f.write_text(
        json.dumps(
            {
                "ignored_events": [
                    {
                        "title": "Bad",
                        "ts_utc": "2026-04-15T14:30:00Z",
                        "reason": "x",
                    }
                ]
            }
        )
    )
    res = load_overrides(f)
    target = datetime(2026, 4, 15, 14, 30, tzinfo=UTC)
    assert res.is_ignored(title="Bad", ts_utc=target) is True
    # Different title — not ignored
    assert res.is_ignored(title="Other", ts_utc=target) is False
    # Different time — not ignored
    other_time = datetime(2026, 4, 15, 14, 31, tzinfo=UTC)
    assert res.is_ignored(title="Bad", ts_utc=other_time) is False


def test_malformed_json_returns_empty(tmp_path: Path) -> None:
    f = tmp_path / "ov.json"
    f.write_text("not json {{{")
    res = load_overrides(f)
    assert res.verified_events == []
    assert res.ignored_events == []


def test_malformed_event_skipped_others_loaded(tmp_path: Path) -> None:
    """One bad entry shouldn't kill the whole file."""
    f = tmp_path / "ov.json"
    f.write_text(
        json.dumps(
            {
                "verified_events": [
                    {"missing_required_fields": True},  # bad
                    {
                        "title": "Good",
                        "ts_utc": "2026-05-08T14:30:00Z",
                        "instrument_raw": "USD",
                        "restriction": True,
                    },
                ]
            }
        )
    )
    res = load_overrides(f)
    assert len(res.verified_events) == 1  # bad skipped, good loaded
    assert res.verified_events[0].title == "Good"
