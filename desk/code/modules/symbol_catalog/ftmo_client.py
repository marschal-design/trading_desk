"""FTMO public-API client for the /symbols + /economic-calendar endpoints.

These endpoints are undocumented but stable (FTMO's own PHP backend at
gw2.ftmo.com). NO auth, NO rate-limit headers observed. Schema can
change without warning — Pydantic strict-mode catches drift.

Endpoints:
  GET /public-api/v1/symbols           — full tradable catalog
  GET /public-api/v1/economic-calendar — events with restriction flag
                                         (max 14 calendar day window)

For news-importer use of /economic-calendar, see news_importer module.
This client lives in symbol_catalog because /symbols is the foundation.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from errors.taxonomy import ObservabilityError, PersistentError

_log = logging.getLogger(__name__)

FTMO_BASE = "https://gw2.ftmo.com/public-api/v1"
DEFAULT_TIMEOUT_S = 15.0


# ============================================================================
# Pydantic models
# ============================================================================


class FTMOSymbol(BaseModel):
    """One row from /symbols. extra='allow' so backend additions don't break."""

    model_config = ConfigDict(frozen=True, extra="allow")

    symbol: str  # display name e.g. "AUD/CAD"
    cleanSymbol: str  # canonical e.g. "AUDCAD"
    assetClass: str  # "Forex" / "Metals CFD" / "Crypto CFD" / "Equities CFD" / etc.
    aliases: str = ""  # may be comma/space separated, free-form
    symbolName: str  # human-readable e.g. "Australian Dollar vs Canadian Dollar"
    digits: int = 5
    commission: float | None = None
    commissionType: str | None = None


class FTMOSymbolsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    items: list[FTMOSymbol]


class FTMOEvent(BaseModel):
    """One row from /economic-calendar. extra='allow' for safe schema drift."""

    model_config = ConfigDict(frozen=True, extra="allow")

    title: str
    impact: str  # low / medium / high / holiday
    instrument: str  # may be multi like "USD + US Indices + XAUUSD + DXY"
    restriction: bool
    eventType: str = "normal"  # normal / all-day
    date: str  # ISO 8601 with timezone
    forecast: str | None = None
    previous: str | None = None
    actual: str | None = None
    youtubeLink: str | None = None
    articleLink: str | None = None


class FTMOCalendarResponse(BaseModel):
    model_config = ConfigDict(extra="allow")
    items: list[FTMOEvent] = Field(default_factory=list)


class FTMOError(PersistentError):
    """FTMO API returned non-2xx or schema-invalid response."""


# ============================================================================
# Client
# ============================================================================


class FTMOClient:
    """Async HTTP client for FTMO endpoints.

    Caller is responsible for higher-level retry / circuit-breaker behavior.
    This client just wraps one HTTP call + Pydantic validation per method.
    """

    def __init__(
        self,
        *,
        base_url: str = FTMO_BASE,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        user_agent: str = "desk-platform/0.1 (research)",
    ) -> None:
        self.base_url = base_url
        self.timeout = aiohttp.ClientTimeout(total=timeout_s)
        self.user_agent = user_agent

    async def fetch_symbols(self) -> list[FTMOSymbol]:
        """GET /symbols. Returns full tradable catalog."""
        url = f"{self.base_url}/symbols"
        data = await self._get_json(url)
        try:
            return FTMOSymbolsResponse(**data).items
        except ValidationError as e:
            raise FTMOError(
                "FTMO /symbols schema validation failed",
                context={"errors": e.errors()[:5]},
                cause=e,
            ) from e

    async def fetch_calendar(
        self,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> list[FTMOEvent]:
        """GET /economic-calendar. Max window = 14 calendar days.

        If both date_from and date_to are None, returns FTMO default
        (typically today + early morning next day).

        Raises FTMOError on HTTP 4xx/5xx (incl. DATE_RANGE_VIOLATED).
        """
        url = f"{self.base_url}/economic-calendar"
        params: dict[str, str] = {}
        if date_from is not None and date_to is not None:
            if (date_to - date_from).days > 14:
                raise FTMOError(
                    "FTMO /economic-calendar window > 14 days (DATE_RANGE_VIOLATED expected)",
                    context={"days": (date_to - date_from).days},
                )
            params["dateFrom"] = date_from.isoformat()
            params["dateTo"] = date_to.isoformat()
        elif date_from is not None or date_to is not None:
            raise FTMOError(
                "FTMO /economic-calendar: dateFrom + dateTo must both be set or both omitted"
            )

        data = await self._get_json(url, params=params or None)
        try:
            return FTMOCalendarResponse(**data).items
        except ValidationError as e:
            raise FTMOError(
                "FTMO /economic-calendar schema validation failed",
                context={"errors": e.errors()[:5]},
                cause=e,
            ) from e

    async def fetch_calendar_chunked(
        self,
        date_from: datetime,
        date_to: datetime,
    ) -> list[FTMOEvent]:
        """Fetch a wider window by chaining 14-day chunks. Deduplicates by
        (date, title, instrument) tuple.
        """
        all_events: list[FTMOEvent] = []
        seen: set[tuple[str, str, str]] = set()
        cur = date_from
        while cur < date_to:
            chunk_end = min(cur + timedelta(days=14), date_to)
            try:
                chunk = await self.fetch_calendar(date_from=cur, date_to=chunk_end)
            except FTMOError as e:
                _log.warning("calendar chunk %s..%s failed: %s", cur, chunk_end, e)
                cur = chunk_end + timedelta(seconds=1)
                continue
            for ev in chunk:
                key = (ev.date, ev.title, ev.instrument)
                if key in seen:
                    continue
                seen.add(key)
                all_events.append(ev)
            cur = chunk_end + timedelta(seconds=1)
        return all_events

    async def _get_json(self, url: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with (
                aiohttp.ClientSession(timeout=self.timeout) as session,
                session.get(url, params=params, headers={"User-Agent": self.user_agent}) as resp,
            ):
                if resp.status >= 400:
                    body = await resp.text()
                    # Detect DATE_RANGE_VIOLATED for clearer error
                    error_code = ""
                    try:
                        body_json = await resp.json(content_type=None)
                        error_code = body_json.get("errorCode", "")
                    except Exception:  # noqa: BLE001
                        pass
                    raise FTMOError(
                        f"FTMO HTTP {resp.status}",
                        context={
                            "url": url,
                            "params": params,
                            "errorCode": error_code,
                            "body": body[:200],
                        },
                    )
                return await resp.json()
        except aiohttp.ClientError as e:
            raise ObservabilityError(
                "FTMO HTTP client error", context={"url": url, "error": str(e)}, cause=e
            ) from e


# Convenience for one-off scripts
def utc_now() -> datetime:
    return datetime.now(tz=UTC)
