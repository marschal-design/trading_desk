"""Tests for bus.message — envelope + topic matching."""

from __future__ import annotations

from bus.message import MessageEnvelope, topic_matches


class TestMessageEnvelope:
    def test_basic_construction(self) -> None:
        env = MessageEnvelope(
            topic="logs.metrics",
            sender="logging-module",
            payload={"events_per_sec": 12},
        )
        assert env.topic == "logs.metrics"
        assert env.sender == "logging-module"
        assert env.payload == {"events_per_sec": 12}
        assert env.message_id  # uuid generated
        assert env.ts_utc.tzinfo is not None

    def test_correlation_id_default_none(self) -> None:
        env = MessageEnvelope(topic="x", sender="y")
        assert env.correlation_id is None

    def test_round_trip_json(self) -> None:
        env = MessageEnvelope(
            topic="trade.entry",
            sender="strat",
            payload={"price": 1.0834, "size": 0.5},
            correlation_id="trade-uuid",
        )
        raw = env.to_json()
        parsed = MessageEnvelope.from_json(raw)
        assert parsed.topic == env.topic
        assert parsed.sender == env.sender
        assert parsed.payload == env.payload
        assert parsed.correlation_id == "trade-uuid"
        assert parsed.message_id == env.message_id

    def test_immutable(self) -> None:
        env = MessageEnvelope(topic="x", sender="y")
        try:
            env.topic = "changed"  # type: ignore[misc]
        except Exception:
            return
        raise AssertionError("envelope should be frozen")


class TestTopicMatching:
    def test_exact_match(self) -> None:
        assert topic_matches("logs.metrics", "logs.metrics") is True
        assert topic_matches("logs.metrics", "logs.events") is False

    def test_single_wildcard(self) -> None:
        assert topic_matches("logs.*", "logs.metrics") is True
        assert topic_matches("logs.*", "logs.events") is True
        # * does NOT cross dots
        assert topic_matches("logs.*", "logs.metrics.detail") is False

    def test_double_wildcard(self) -> None:
        assert topic_matches("logs.**", "logs.metrics") is True
        assert topic_matches("logs.**", "logs.metrics.detail") is True
        assert topic_matches("logs.**", "logs") is True  # zero-segment match
        assert topic_matches("logs.**", "trade.entry") is False  # wrong root

    def test_top_level_wildcards(self) -> None:
        assert topic_matches("*", "logs") is True
        assert topic_matches("*", "logs.metrics") is False  # single only
        assert topic_matches("**", "logs.metrics.detail") is True

    def test_mid_wildcard(self) -> None:
        assert topic_matches("trade.*.entry", "trade.audusd.entry") is True
        assert topic_matches("trade.*.entry", "trade.audusd.exit") is False

    def test_empty_topic(self) -> None:
        # Empty topic = single empty segment. ** matches anything (including this);
        # * matches a single segment (which "" technically is).
        assert topic_matches("**", "") is True
        assert topic_matches("*", "") is True
        # Multi-segment patterns don't match empty
        assert topic_matches("logs.*", "") is False
