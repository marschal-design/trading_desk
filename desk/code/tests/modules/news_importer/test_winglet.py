"""NewsImporterWinglet tests — bus events_query topic (Phase 6c.3).

The poller is disabled (poll_interval_s is large) so tests focus on the
events_query topic handler over a real bus.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.factory import DBFactory
from db.models.logs import EconomicEvent
from modules.news_importer.winglet import NEWS_PRE_WINDOW, NewsImporterWinglet

_TEST_PORT = 28804
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


def _seed_events(logs_engine) -> None:
    """Seed 4 events around 'now' for predictable query results."""
    now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    with Session(logs_engine) as s:
        # Restricted USD event 1 hour ago
        s.add(
            EconomicEvent(
                ts_utc=now - timedelta(hours=1),
                title="NFP",
                instrument_raw="USD",
                impact="high",
                restriction=True,
                event_type="normal",
                forecast="180K",
                previous="175K",
                actual="190K",
                fetched_at=now,
            )
        )
        # Non-restricted EUR event 2 hours from now
        s.add(
            EconomicEvent(
                ts_utc=now + timedelta(hours=2),
                title="EU Trade Balance",
                instrument_raw="EUR",
                impact="medium",
                restriction=False,
                event_type="normal",
                forecast=None,
                previous="20B",
                actual=None,
                fetched_at=now,
            )
        )
        # Restricted JPY event tomorrow
        s.add(
            EconomicEvent(
                ts_utc=now + timedelta(days=1),
                title="BoJ Rate",
                instrument_raw="JPY",
                impact="high",
                restriction=True,
                event_type="normal",
                forecast="0.1%",
                previous="0.1%",
                actual=None,
                fetched_at=now,
            )
        )
        # OLD USD event from 30 days ago (outside default 14d window)
        s.add(
            EconomicEvent(
                ts_utc=now - timedelta(days=30),
                title="CPI",
                instrument_raw="USD",
                impact="high",
                restriction=True,
                event_type="normal",
                forecast=None,
                previous=None,
                actual="3.4%",
                fetched_at=now,
            )
        )
        s.commit()


@pytest.fixture
def winglet_setup():
    factory = DBFactory()
    logs_engine = factory.logs_engine()
    analytics_engine = factory.analytics_engine()
    _seed_events(logs_engine)
    yield logs_engine, analytics_engine
    factory.dispose_all()


@pytest.mark.asyncio
async def test_events_query_returns_window(winglet_setup) -> None:
    logs_engine, analytics_engine = winglet_setup

    async with _running_server():
        client = BusClient(name="t-client", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("news.request.events.response", on_resp)

        wg = NewsImporterWinglet(
            logs_engine=logs_engine,
            analytics_engine=analytics_engine,
            bus_url=_TEST_URL,
            poll_interval_s=9999.0,  # poller idle
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Query window: last 14d → next 14d
        now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
        await client.publish(
            "news.request.events",
            {
                "start_iso": (now - timedelta(days=14)).isoformat(),
                "end_iso": (now + timedelta(days=14)).isoformat(),
            },
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        # 3 in window (NFP -1h, EUR +2h, JPY +1d); CPI -30d excluded
        assert len(body["result"]) == 3
        titles = [e["title"] for e in body["result"]]
        assert "NFP" in titles and "BoJ Rate" in titles and "EU Trade Balance" in titles
        assert "CPI" not in titles

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_events_query_restricted_only(winglet_setup) -> None:
    logs_engine, analytics_engine = winglet_setup

    async with _running_server():
        client = BusClient(name="t-client2", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("news.request.events.response", on_resp)

        wg = NewsImporterWinglet(
            logs_engine=logs_engine,
            analytics_engine=analytics_engine,
            bus_url=_TEST_URL,
            poll_interval_s=9999.0,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
        await client.publish(
            "news.request.events",
            {
                "start_iso": (now - timedelta(days=14)).isoformat(),
                "end_iso": (now + timedelta(days=14)).isoformat(),
                "restricted_only": True,
            },
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        # Only NFP + BoJ Rate are restricted in the window
        assert len(body["result"]) == 2
        for ev in body["result"]:
            assert ev["restriction"] is True

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_events_query_instrument_filter(winglet_setup) -> None:
    logs_engine, analytics_engine = winglet_setup

    async with _running_server():
        client = BusClient(name="t-client3", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("news.request.events.response", on_resp)

        wg = NewsImporterWinglet(
            logs_engine=logs_engine,
            analytics_engine=analytics_engine,
            bus_url=_TEST_URL,
            poll_interval_s=9999.0,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
        await client.publish(
            "news.request.events",
            {
                "start_iso": (now - timedelta(days=14)).isoformat(),
                "end_iso": (now + timedelta(days=14)).isoformat(),
                "instrument_filter": "usd",  # case-insensitive
            },
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        # Only NFP (USD) matches in the window
        assert len(body["result"]) == 1
        assert body["result"][0]["title"] == "NFP"

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_events_query_missing_window_fields(winglet_setup) -> None:
    logs_engine, analytics_engine = winglet_setup

    async with _running_server():
        client = BusClient(name="t-client4", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("news.request.events.response", on_resp)

        wg = NewsImporterWinglet(
            logs_engine=logs_engine,
            analytics_engine=analytics_engine,
            bus_url=_TEST_URL,
            poll_interval_s=9999.0,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        await client.publish("news.request.events", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=2.0)
        body = responses[0].payload
        assert body["ok"] is False
        assert "required" in body["error"]["message"]

        await wg.stop()
        await client.close()


# ---------- Imminent dispatch: identity + restart safety (audit M7/M8) ----------


def _seed_event_opening_now(logs_engine, *, title: str = "NFP") -> int:
    """One restricted event whose 70-minute no-trade window opens ~1 min ago."""
    now = datetime.now(tz=UTC)
    with Session(logs_engine) as s:
        ev = EconomicEvent(
            ts_utc=now + NEWS_PRE_WINDOW - timedelta(minutes=1),
            title=title,
            instrument_raw="USD",
            impact="high",
            restriction=True,
            event_type="normal",
            forecast=None,
            previous=None,
            actual=None,
            fetched_at=now,
        )
        s.add(ev)
        s.commit()
        return int(ev.id)


def _winglet(logs_engine, analytics_engine) -> NewsImporterWinglet:
    return NewsImporterWinglet(
        logs_engine=logs_engine,
        analytics_engine=analytics_engine,
        bus_url="ws://127.0.0.1:1",  # publish is patched in these tests
        poll_interval_s=9999.0,
    )


@pytest.mark.asyncio
async def test_event_id_is_the_row_primary_key(winglet_setup) -> None:
    """Two distinct events whose 40-char title prefix is identical must not collide.

    The old id hashed (minute, first 40 chars of the title, instrument); two long
    titles sharing that prefix produced the same id, so the second was never
    dispatched (M8). The PK never collides.
    """
    logs_engine, analytics_engine = winglet_setup
    now = datetime.now(tz=UTC)
    shared_prefix = "US Consumer Price Index Year over Year s"
    with Session(logs_engine) as s:
        first = EconomicEvent(
            ts_utc=now,
            title=f"{shared_prefix} (core)",
            instrument_raw="USD",
            impact="high",
            restriction=True,
            event_type="normal",
            fetched_at=now,
        )
        second = EconomicEvent(
            ts_utc=now,
            title=f"{shared_prefix} (headline)",
            instrument_raw="USD",
            impact="high",
            restriction=True,
            event_type="normal",
            fetched_at=now,
        )
        s.add_all([first, second])
        s.commit()
        ids = (int(first.id), int(second.id))

    assert first.title[:40] == second.title[:40], "the fixture must exercise the collision"
    wg = _winglet(logs_engine, analytics_engine)
    assert wg._event_id_for(first) == str(ids[0])
    assert wg._event_id_for(second) == str(ids[1])
    assert wg._event_id_for(first) != wg._event_id_for(second)


@pytest.mark.asyncio
async def test_a_restart_does_not_redispatch_the_same_event(winglet_setup, monkeypatch) -> None:
    """The dispatch trail in analytics.db is what stops a second auto-close (M7)."""
    logs_engine, analytics_engine = winglet_setup
    _seed_event_opening_now(logs_engine)
    published: list[str] = []

    async def _fake_publish(topic, payload, **kwargs):  # noqa: ANN001, ANN003, ANN202
        published.append(topic)

    wg = _winglet(logs_engine, analytics_engine)
    monkeypatch.setattr(wg, "publish", _fake_publish)
    monkeypatch.setattr(wg, "_publish_audit", lambda **kwargs: asyncio.sleep(0))

    assert await wg.dispatch_imminent_now() == 1
    assert len(published) == 1

    # A new process (same databases) must remember it already fired.
    restarted = _winglet(logs_engine, analytics_engine)
    restarted._dispatched_event_ids.update(restarted.load_dispatched_ids())
    monkeypatch.setattr(restarted, "publish", _fake_publish)
    monkeypatch.setattr(restarted, "_publish_audit", lambda **kwargs: asyncio.sleep(0))

    assert await restarted.dispatch_imminent_now() == 0
    assert len(published) == 1


@pytest.mark.asyncio
async def test_the_trail_is_written_even_if_the_publish_fails(winglet_setup, monkeypatch) -> None:
    """Trail-before-publish: a failed publish must not become a second attempt later."""
    logs_engine, analytics_engine = winglet_setup
    _seed_event_opening_now(logs_engine)

    async def _boom(topic, payload, **kwargs):  # noqa: ANN001, ANN003, ANN202
        raise RuntimeError("bus down")

    wg = _winglet(logs_engine, analytics_engine)
    monkeypatch.setattr(wg, "publish", _boom)
    monkeypatch.setattr(wg, "_publish_audit", lambda **kwargs: asyncio.sleep(0))

    assert await wg.dispatch_imminent_now() == 0  # nothing was delivered
    assert wg.load_dispatched_ids(), "the attempt must still be recorded as handled"
