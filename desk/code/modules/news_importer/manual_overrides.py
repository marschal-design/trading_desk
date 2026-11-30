"""Manual override JSON support — desk/compliance/manual_events_override.json.

Two sections:
  verified_events: events user manually added (force-include even if API
    didn't return them)
  ignored_events: false positives the user wants to suppress

Format:
{
  "verified_events": [
    {
      "title": "FOMC Press Conference",
      "ts_utc": "2026-03-18T18:00:00Z",
      "instrument_raw": "USD + US Indices + XAUUSD + DXY",
      "impact": "high",
      "restriction": true,
      "event_type": "normal",
      "verified_by": "Stijn",
      "verified_at": "2026-03-15T10:00:00Z",
      "notes": "Confirmed via Fed schedule"
    }
  ],
  "ignored_events": [
    {
      "title": "Some bad scrape",
      "ts_utc": "2026-04-15T14:30:00Z",
      "reason": "false positive — actually USD only"
    }
  ]
}

If the file doesn't exist, both lists are empty.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from dateutil.parser import isoparse

from modules.symbol_catalog.ftmo_client import FTMOEvent

_log = logging.getLogger(__name__)

DEFAULT_OVERRIDE_PATH = Path("desk/compliance/manual_events_override.json")


@dataclass
class IgnoredEvent:
    title: str
    ts_utc: datetime
    reason: str


@dataclass
class ManualOverrides:
    verified_events: list[FTMOEvent] = field(default_factory=list)
    ignored_events: list[IgnoredEvent] = field(default_factory=list)

    def is_ignored(self, *, title: str, ts_utc: datetime) -> bool:
        return any(ig.title == title and ig.ts_utc == ts_utc for ig in self.ignored_events)


def load_overrides(path: Path = DEFAULT_OVERRIDE_PATH) -> ManualOverrides:
    """Load + parse the override file. Returns empty ManualOverrides if
    file doesn't exist or parse fails (logs warning).
    """
    if not path.exists():
        return ManualOverrides()

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Manual overrides file unreadable (%s): %s", path, e)
        return ManualOverrides()

    verified = []
    for raw in data.get("verified_events", []):
        try:
            verified.append(
                FTMOEvent(
                    title=raw["title"],
                    impact=raw.get("impact", "high"),
                    instrument=raw.get("instrument_raw", raw.get("instrument", "")),
                    restriction=bool(raw.get("restriction", True)),
                    eventType=raw.get("event_type", "normal"),
                    date=raw["ts_utc"],
                )
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("Skipping malformed verified_event: %s", e)

    ignored = []
    for raw in data.get("ignored_events", []):
        try:
            ts = isoparse(raw["ts_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            ignored.append(
                IgnoredEvent(
                    title=raw["title"],
                    ts_utc=ts.astimezone(UTC),
                    reason=raw.get("reason", ""),
                )
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("Skipping malformed ignored_event: %s", e)

    return ManualOverrides(verified_events=verified, ignored_events=ignored)
