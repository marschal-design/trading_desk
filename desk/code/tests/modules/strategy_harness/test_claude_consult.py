"""Tests for ClaudeConsultRunner + StrategyBase.claude_consult wiring (Phase 7g)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from db.base import CacheBase
from db.models import ClaudeConsultCache
from modules.strategy_harness.account_handle import ConsultDecision
from modules.strategy_harness.claude_consult import (
    ClaudeConsultRunner,
    ConsultConfig,
    hash_setup,
)

# ---------- Helpers ----------


def _make_cache_engine():
    """Build an in-memory cache.db with the ClaudeConsultCache table."""
    engine = create_engine("sqlite:///:memory:", future=True)
    CacheBase.metadata.create_all(engine)
    return engine


def _make_setup(direction: str = "long", entry: float = 0.65) -> dict:
    return {
        "instrument": "AUDUSD",
        "direction": direction,
        "entry": entry,
        "stop": entry - 0.001,
        "target": entry + 0.002,
    }


# ---------- hash_setup ----------


class TestHashSetup:
    def test_stable_across_key_order(self) -> None:
        a = {"x": 1, "y": 2, "z": 3}
        b = {"z": 3, "y": 2, "x": 1}
        assert hash_setup("s1", a) == hash_setup("s1", b)

    def test_strategy_id_namespacing(self) -> None:
        setup = _make_setup()
        assert hash_setup("audusd-asia", setup) != hash_setup("eurusd-bracket", setup)

    def test_different_setup_different_hash(self) -> None:
        assert hash_setup("s1", _make_setup(direction="long")) != hash_setup(
            "s1", _make_setup(direction="short")
        )


# ---------- ConsultConfig disabled fast-path ----------


class TestConsultDisabledFastPath:
    def test_disabled_returns_fallback_disabled(self) -> None:
        engine = _make_cache_engine()
        called: list[tuple[str, float]] = []

        def fake_sub(prompt: str, timeout: float) -> str:
            called.append((prompt, timeout))
            return '{"approved": true, "reason": "x", "confidence": 0.9}'

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=False)
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.approved is True
        assert decision.source == "fallback_disabled"
        assert decision.latency_ms == 0
        # Subprocess never ran; cache untouched
        assert called == []
        with Session(engine) as s:
            rows = s.query(ClaudeConsultCache).all()
        assert rows == []


# ---------- Cache hit path ----------


class TestCacheHit:
    def test_second_call_uses_cache(self) -> None:
        engine = _make_cache_engine()
        sub_call_count = {"n": 0}

        def fake_sub(prompt: str, timeout: float) -> str:
            sub_call_count["n"] += 1
            return '{"approved": true, "reason": "ok", "confidence": 0.85}'

        audit_emits: list[tuple[str, dict]] = []

        def fake_audit(topic: str, payload: dict) -> None:
            audit_emits.append((topic, payload))

        runner = ClaudeConsultRunner(
            cache_engine=engine,
            subprocess_runner=fake_sub,
            audit_publisher=fake_audit,
        )
        cfg = ConsultConfig(enabled=True, cache_ttl_seconds=3600)
        setup = _make_setup()

        first = runner.run_consult(strategy_id="s1", instance_id="i1", setup=setup, config=cfg)
        assert first.approved is True
        assert first.source == "claude"
        assert sub_call_count["n"] == 1

        second = runner.run_consult(strategy_id="s1", instance_id="i1", setup=setup, config=cfg)
        assert second.approved is True
        assert second.source == "cache"
        # Subprocess only ran once
        assert sub_call_count["n"] == 1
        # Two audit emits — both redacted (no full prompt)
        assert len(audit_emits) == 2
        for _topic, payload in audit_emits:
            ctx = payload["context_json"]
            assert "setup_hash" in ctx
            assert "full_prompt" not in payload
            assert "full_prompt" not in ctx
            assert "full_response" not in payload

    def test_expired_cache_row_is_ignored(self) -> None:
        engine = _make_cache_engine()
        setup = _make_setup()
        h = hash_setup("s1", setup)
        # Pre-seed a stale row that already expired
        with Session(engine) as s:
            s.add(
                ClaudeConsultCache(
                    setup_hash=h,
                    strategy_id="s1",
                    instance_id="i_old",
                    decision_approved=True,
                    decision_reason="stale",
                    decision_confidence=0.5,
                    decision_source="claude",
                    latency_ms=42,
                    full_prompt="p",
                    full_response="r",
                    setup_payload_json=setup,
                    expires_at=datetime.now(tz=UTC) - timedelta(seconds=10),
                )
            )
            s.commit()
        sub_count = {"n": 0}

        def fake_sub(prompt: str, timeout: float) -> str:
            sub_count["n"] += 1
            return '{"approved": false, "reason": "fresh", "confidence": 0.1}'

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True)
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i_new", setup=setup, config=cfg
        )
        # Subprocess ran (stale was rejected) and decision reflects fresh result
        assert sub_count["n"] == 1
        assert decision.approved is False
        assert decision.reason == "fresh"


# ---------- Fallback paths ----------


class TestFallbacks:
    def test_timeout_with_on_timeout_approve(self) -> None:
        engine = _make_cache_engine()

        def fake_sub(prompt: str, timeout: float) -> str:
            raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True, on_timeout="approve")
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.approved is True
        assert decision.source == "fallback_timeout"

    def test_timeout_with_on_timeout_deny(self) -> None:
        engine = _make_cache_engine()

        def fake_sub(prompt: str, timeout: float) -> str:
            raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True, on_timeout="deny")
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.approved is False
        assert decision.source == "fallback_timeout"

    def test_error_with_on_error_deny(self) -> None:
        engine = _make_cache_engine()

        def fake_sub(prompt: str, timeout: float) -> str:
            raise RuntimeError("claude CLI exploded")

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True, on_error="deny")
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.approved is False
        assert decision.source == "fallback_error"


# ---------- Response parsing ----------


class TestResponseParsing:
    def test_parses_last_line_json(self) -> None:
        engine = _make_cache_engine()

        def fake_sub(prompt: str, timeout: float) -> str:
            return (
                "Some preamble text\n"
                "More analysis here\n"
                '{"approved": true, "reason": "valid setup", "confidence": 0.9}\n'
            )

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True)
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.approved is True
        assert decision.reason == "valid setup"
        assert decision.confidence == pytest.approx(0.9)

    def test_malformed_response_uses_fallback(self) -> None:
        engine = _make_cache_engine()

        def fake_sub(prompt: str, timeout: float) -> str:
            return "not valid json on any line\nstill not json\n"

        runner = ClaudeConsultRunner(cache_engine=engine, subprocess_runner=fake_sub)
        cfg = ConsultConfig(enabled=True, on_error="approve")
        decision = runner.run_consult(
            strategy_id="s1", instance_id="i1", setup=_make_setup(), config=cfg
        )
        assert decision.source == "fallback_error"
        # on_error=approve → approved=True
        assert decision.approved is True


# ---------- Eviction ----------


class TestEviction:
    def test_evict_expired_only(self) -> None:
        engine = _make_cache_engine()
        now = datetime.now(tz=UTC)
        with Session(engine) as s:
            s.add_all(
                [
                    ClaudeConsultCache(
                        setup_hash="h_old",
                        strategy_id="s1",
                        instance_id="i",
                        decision_approved=True,
                        decision_reason="",
                        decision_source="claude",
                        latency_ms=0,
                        full_prompt="",
                        full_response="",
                        setup_payload_json={},
                        expires_at=now - timedelta(hours=1),
                    ),
                    ClaudeConsultCache(
                        setup_hash="h_fresh",
                        strategy_id="s1",
                        instance_id="i",
                        decision_approved=True,
                        decision_reason="",
                        decision_source="claude",
                        latency_ms=0,
                        full_prompt="",
                        full_response="",
                        setup_payload_json={},
                        expires_at=now + timedelta(hours=1),
                    ),
                ]
            )
            s.commit()
        runner = ClaudeConsultRunner(cache_engine=engine)
        deleted = runner.evict_expired()
        assert deleted == 1
        with Session(engine) as s:
            remaining = s.query(ClaudeConsultCache).all()
        assert len(remaining) == 1
        assert remaining[0].setup_hash == "h_fresh"


# ---------- Audit redaction ----------


class TestAuditRedaction:
    def test_audit_payload_excludes_prompt_body(self) -> None:
        engine = _make_cache_engine()
        secret_setup = {"trade_idea": "very_proprietary_value_42"}

        def fake_sub(prompt: str, timeout: float) -> str:
            # Sanity check: prompt actually contains the secret on the way in
            assert "very_proprietary_value_42" in prompt
            return '{"approved": true, "reason": "fine", "confidence": 1.0}'

        emits: list[tuple[str, dict]] = []
        runner = ClaudeConsultRunner(
            cache_engine=engine,
            subprocess_runner=fake_sub,
            audit_publisher=lambda t, p: emits.append((t, p)),
        )
        runner.run_consult(
            strategy_id="s1",
            instance_id="i1",
            setup=secret_setup,
            config=ConsultConfig(enabled=True),
        )
        # Audit emit must NOT contain the secret value anywhere
        serialized = json.dumps(emits)
        assert "very_proprietary_value_42" not in serialized
        # But it SHOULD contain the hash
        assert "setup_hash" in serialized
        # And full prompt/response live in cache.db
        with Session(engine) as s:
            row = s.query(ClaudeConsultCache).one()
        assert "very_proprietary_value_42" in row.full_prompt


# ---------- StrategyBase wiring ----------


class TestStrategyBaseWiring:
    """Ensure StrategyBase.claude_consult / claude_consult_active_trade dispatch
    to the injected runner with the correct ConsultConfig.
    """

    def _make_strategy(self):
        from modules.strategy_harness.strategy_base import StrategyBase

        class MinimalStrat(StrategyBase):
            name = "x"
            magic_base = 1
            template_version = "0.0.1"

            def init(self) -> bool:
                return True

            def start(self, account_handle):  # noqa: ANN001
                return True

            def stop(self) -> bool:
                return True

            def kill(self) -> bool:
                return True

            def heartbeat(self) -> dict:
                return {"status": "running", "last_action": "", "open_positions_count": 0}

            def get_state(self) -> dict:
                return {}

            def update_config(self, diff) -> bool:  # noqa: ANN001
                return True

            def on_position_update(self, event) -> None:  # noqa: ANN001
                pass

        return MinimalStrat(instance_path="/tmp/x")

    def test_no_runner_returns_fallback_disabled(self) -> None:
        strat = self._make_strategy()
        decision = strat.claude_consult({"foo": "bar"})
        assert decision.approved is True
        assert decision.source == "fallback_disabled"

    def test_runner_dispatches_with_pre_trade_config(self) -> None:
        strat = self._make_strategy()
        captured: dict = {}

        class FakeRunner:
            def run_consult(self, *, strategy_id, instance_id, setup, config):
                captured["strategy_id"] = strategy_id
                captured["instance_id"] = instance_id
                captured["setup"] = setup
                captured["config"] = config
                return ConsultDecision(
                    approved=True,
                    reason="ok",
                    confidence=0.5,
                    source="claude",
                    latency_ms=10,
                )

        pre_cfg = ConsultConfig(enabled=True, timeout_seconds=3.0)
        active_cfg = ConsultConfig(enabled=False)
        strat._consult_runner = FakeRunner()
        strat._consult_pre_trade_config = pre_cfg
        strat._consult_active_trade_config = active_cfg
        strat._strategy_id_for_consult = "v17_sol"
        strat._instance_id_for_consult = "v17_sol.acc.run1"

        decision = strat.claude_consult({"x": 1})
        assert decision.source == "claude"
        assert captured["strategy_id"] == "v17_sol"
        assert captured["instance_id"] == "v17_sol.acc.run1"
        assert captured["setup"] == {"x": 1}
        # Pre-trade method must dispatch with PRE-trade config, not active
        assert captured["config"] is pre_cfg

    def test_active_trade_method_dispatches_with_active_config(self) -> None:
        strat = self._make_strategy()
        captured: dict = {}

        class FakeRunner:
            def run_consult(self, *, strategy_id, instance_id, setup, config):
                captured["config"] = config
                return ConsultDecision(
                    approved=False,
                    reason="time to close",
                    confidence=None,
                    source="claude",
                    latency_ms=15,
                )

        pre_cfg = ConsultConfig(enabled=False)
        active_cfg = ConsultConfig(enabled=True, timeout_seconds=2.5)
        strat._consult_runner = FakeRunner()
        strat._consult_pre_trade_config = pre_cfg
        strat._consult_active_trade_config = active_cfg
        strat._strategy_id_for_consult = "v17"
        strat._instance_id_for_consult = "v17.acc.run1"

        decision = strat.claude_consult_active_trade({"in_trade_minutes": 30})
        assert decision.approved is False
        assert captured["config"] is active_cfg
