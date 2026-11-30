"""AdminWatchdog (G role 2) — gate-reject streak detection -> operator alert."""

from __future__ import annotations

import pytest

from bus.message import MessageEnvelope
from modules.claude_cli_admin.watchdog import AdminWatchdogWinglet


def _rejected(iid: str, reason: str = "dd_breach") -> MessageEnvelope:
    return MessageEnvelope(
        topic=f"strategy.trade_rejected.{iid}",
        sender="t",
        payload={"instance_id": iid, "reason": reason},
    )


def _opened(iid: str) -> MessageEnvelope:
    return MessageEnvelope(
        topic=f"strategy.trade_opened.{iid}", sender="t", payload={"instance_id": iid}
    )


def _wg_with_capture(threshold: int = 3):
    wg = AdminWatchdogWinglet(reject_streak_threshold=threshold)
    sent: list[tuple[str, dict]] = []

    async def _cap(topic: str, payload: dict) -> None:
        sent.append((topic, payload))

    wg.publish = _cap  # type: ignore[method-assign]
    return wg, sent


IID = "v2-btc.18011.demo5.V11"


@pytest.mark.asyncio
async def test_alerts_at_threshold_then_not_again() -> None:
    wg, sent = _wg_with_capture(threshold=3)
    await wg.on_message(_rejected(IID))
    await wg.on_message(_rejected(IID))
    assert sent == []  # below threshold

    await wg.on_message(_rejected(IID))  # 3rd → alert
    assert len(sent) == 1
    topic, payload = sent[0]
    assert topic == "notify.send"
    assert payload["severity"] == "warn"
    assert payload["source"] == "admin-watchdog"
    assert "dd_breach" in payload["body"]
    assert IID in payload["title"]

    await wg.on_message(_rejected(IID))  # 4th → no re-alert this streak
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_fill_resets_streak_and_rearms() -> None:
    wg, sent = _wg_with_capture(threshold=2)
    await wg.on_message(_rejected(IID))
    await wg.on_message(_rejected(IID))  # alert #1
    assert len(sent) == 1

    await wg.on_message(_opened(IID))  # a real fill clears the streak + re-arms
    await wg.on_message(_rejected(IID))
    await wg.on_message(_rejected(IID))  # alert #2 (re-armed)
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_instances_tracked_independently() -> None:
    wg, sent = _wg_with_capture(threshold=2)
    other = "v2-eth.18021.demo6.B5"
    await wg.on_message(_rejected(IID))
    await wg.on_message(_rejected(other))  # different instance — own counter
    assert sent == []  # neither hit 2 yet
    await wg.on_message(_rejected(IID))  # IID hits 2 → alert
    assert len(sent) == 1
    assert IID in sent[0][1]["title"]
