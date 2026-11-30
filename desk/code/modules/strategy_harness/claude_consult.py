"""Claude pre-trade + active-trade consult runner.

Phase 7+ (P5). Encapsulates:
  - Cache lookup (cache.db.claude_consult_cache, TTL 1h, hash-based key)
  - Subprocess invocation of `claude -p ...` with configurable timeout
  - Fallback decision when disabled / timed-out / errored
  - Sensitive-data redaction: full prompt + response only in cache.db with
    TTL deletion; audit log only carries prompt_hash + decision + latency

The runner is injected into `StrategyBase` via the orchestrator's setup
flow. Strategy code calls `self.claude_consult(setup_dict)` which routes
to the runner — strategies never see the subprocess or cache plumbing.

### Sync blocking caveat

`run_consult` blocks the calling thread until either cache hit, subprocess
completion, or timeout. For strategies with `claude_consults.enabled=false`
(V17 ship config) the call returns in <1ms with `source="fallback_disabled"`.
For enabled strategies, a cache miss blocks for up to `timeout_seconds`
(default 5s) which delays the strategy's `on_candle` by that amount.
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, and_, delete, select
from sqlalchemy.orm import Session

from db.models import ClaudeConsultCache

from .account_handle import ConsultDecision

_log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 5.0
DEFAULT_CACHE_TTL = timedelta(hours=1)


@dataclass(frozen=True)
class ConsultConfig:
    """Per-strategy consult settings from `default_config.json.claude_consults.<type>`."""

    enabled: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_S
    on_timeout: str = "approve"  # "approve" | "deny"
    on_error: str = "approve"  # same
    cache_ttl_seconds: int = 3600


def hash_setup(strategy_id: str, setup: dict) -> str:
    """Stable SHA-256 hex of (strategy_id, canonically-serialized setup).

    Canonical = sorted JSON keys + ASCII encoding so the same setup dict
    always hashes identical regardless of dict iteration order. Caller
    is responsible for putting deterministic values into setup (no
    timestamps for current bar, no floats with arbitrary precision —
    round to known precision first).
    """
    canonical = json.dumps(setup, sort_keys=True, separators=(",", ":"))
    h = hashlib.sha256(f"{strategy_id}|{canonical}".encode()).hexdigest()
    return h


class ClaudeConsultRunner:
    """Synchronous Claude consult orchestration with cache + fallback.

    Constructor params:
      cache_engine: cache.db SQLAlchemy engine
      audit_publisher: optional callable(topic, payload) — called with
                       logs.audit topic + payload when each consult fires.
                       None = no audit emit (test mode).
      subprocess_runner: optional callable(prompt, timeout) -> str. Default
                        runs `claude -p {prompt}`. Tests inject a mock to
                        avoid real subprocess.
    """

    def __init__(
        self,
        *,
        cache_engine: Engine,
        audit_publisher: Callable[[str, dict], None] | None = None,
        subprocess_runner: Callable[[str, float], str] | None = None,
    ) -> None:
        self._engine = cache_engine
        self._publish_audit = audit_publisher
        self._run_subprocess = subprocess_runner or self._default_subprocess

    def run_consult(
        self,
        *,
        strategy_id: str,
        instance_id: str,
        setup: dict,
        config: ConsultConfig,
        prompt_template: str | None = None,
    ) -> ConsultDecision:
        """Run a single consult — cache-first, subprocess-second.

        Args:
            strategy_id: strategy template name (cache namespacing)
            instance_id: spawned instance id (audit trail)
            setup: dict of context Claude should see. MUST be canonicalizable.
            config: per-strategy consult settings
            prompt_template: optional Jinja-style template string. If None,
                             a default "Review this setup: {setup_json}"
                             is used.

        Returns:
            ConsultDecision (always — never raises; fallback covers errors).
        """
        if not config.enabled:
            return self._make_disabled_decision()

        setup_hash = hash_setup(strategy_id, setup)
        # Cache check
        cached = self._read_cache(strategy_id, setup_hash)
        if cached is not None:
            self._emit_audit(
                instance_id=instance_id,
                strategy_id=strategy_id,
                setup_hash=setup_hash,
                decision=cached,
            )
            return cached

        # Cache miss → subprocess call
        prompt = self._build_prompt(setup, prompt_template)
        t0 = time.perf_counter()
        try:
            response = self._run_subprocess(prompt, config.timeout_seconds)
            latency_ms = int((time.perf_counter() - t0) * 1000)
            decision = self._parse_response(response, latency_ms)
        except subprocess.TimeoutExpired:
            latency_ms = int(config.timeout_seconds * 1000)
            decision = self._make_fallback(
                source="fallback_timeout",
                reason=f"Claude subprocess timed out after {config.timeout_seconds}s",
                fallback_choice=config.on_timeout,
                latency_ms=latency_ms,
            )
            response = ""
        except Exception as e:  # noqa: BLE001
            latency_ms = int((time.perf_counter() - t0) * 1000)
            _log.warning("Claude consult subprocess error: %s", e)
            decision = self._make_fallback(
                source="fallback_error",
                reason=f"Claude subprocess error: {e}",
                fallback_choice=config.on_error,
                latency_ms=latency_ms,
            )
            response = ""

        # Persist to cache (only if Claude actually ran or fallback fired —
        # fallback_disabled never reaches here)
        self._write_cache(
            strategy_id=strategy_id,
            instance_id=instance_id,
            setup_hash=setup_hash,
            setup=setup,
            decision=decision,
            full_prompt=prompt,
            full_response=response,
            ttl_seconds=config.cache_ttl_seconds,
        )
        self._emit_audit(
            instance_id=instance_id,
            strategy_id=strategy_id,
            setup_hash=setup_hash,
            decision=decision,
        )
        return decision

    # ---------- Cache I/O ----------

    def _read_cache(self, strategy_id: str, setup_hash: str) -> ConsultDecision | None:
        now = datetime.now(tz=UTC)
        try:
            with Session(self._engine) as s:
                row = s.execute(
                    select(ClaudeConsultCache).where(
                        and_(
                            ClaudeConsultCache.strategy_id == strategy_id,
                            ClaudeConsultCache.setup_hash == setup_hash,
                            ClaudeConsultCache.expires_at > now,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    return None
                return ConsultDecision(
                    approved=row.decision_approved,
                    reason=row.decision_reason,
                    confidence=row.decision_confidence,
                    source="cache",
                    latency_ms=0,
                )
        except Exception as e:  # noqa: BLE001
            _log.warning("Claude consult cache read failed: %s", e)
            return None

    def _write_cache(
        self,
        *,
        strategy_id: str,
        instance_id: str,
        setup_hash: str,
        setup: dict,
        decision: ConsultDecision,
        full_prompt: str,
        full_response: str,
        ttl_seconds: int,
    ) -> None:
        expires_at = datetime.now(tz=UTC) + timedelta(seconds=ttl_seconds)
        try:
            with Session(self._engine) as s:
                s.add(
                    ClaudeConsultCache(
                        setup_hash=setup_hash,
                        strategy_id=strategy_id,
                        instance_id=instance_id,
                        decision_approved=decision.approved,
                        decision_reason=decision.reason,
                        decision_confidence=decision.confidence,
                        decision_source=decision.source,
                        latency_ms=decision.latency_ms,
                        full_prompt=full_prompt,
                        full_response=full_response,
                        setup_payload_json=setup,
                        expires_at=expires_at,
                    )
                )
                s.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("Claude consult cache write failed: %s", e)

    def evict_expired(self) -> int:
        """Janitor — delete expired cache rows. Returns count deleted."""
        now = datetime.now(tz=UTC)
        try:
            with Session(self._engine) as s:
                result = s.execute(
                    delete(ClaudeConsultCache).where(ClaudeConsultCache.expires_at <= now)
                )
                s.commit()
                return result.rowcount or 0
        except Exception as e:  # noqa: BLE001
            _log.warning("Claude consult cache eviction failed: %s", e)
            return 0

    # ---------- Subprocess ----------

    @staticmethod
    def _default_subprocess(prompt: str, timeout_seconds: float) -> str:
        """Production subprocess runner — calls `claude -p <prompt>`."""
        result = subprocess.run(
            ["claude", "-p", prompt],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            encoding="utf-8",
        )
        if result.returncode != 0:
            raise RuntimeError(f"Claude CLI returned {result.returncode}: {result.stderr[:200]}")
        return result.stdout

    # ---------- Helpers ----------

    @staticmethod
    def _build_prompt(setup: dict, template: str | None) -> str:
        body = json.dumps(setup, sort_keys=True, indent=2)
        if template:
            return template.format(setup_json=body)
        return (
            "Review this trading setup. Respond with a single JSON object on the "
            'last line: {"approved": bool, "reason": str, "confidence": float}.\n\n'
            f"Setup:\n{body}"
        )

    @staticmethod
    def _parse_response(response: str, latency_ms: int) -> ConsultDecision:
        """Extract decision JSON from Claude's response.

        Strict format: last non-empty line of stdout is a single JSON object
        with keys approved (bool), reason (str), confidence (float | None).
        Anything else → treated as error.
        """
        lines = [line.strip() for line in response.strip().splitlines() if line.strip()]
        if not lines:
            raise ValueError("Claude returned empty response")
        try:
            parsed = json.loads(lines[-1])
        except json.JSONDecodeError as e:
            raise ValueError(f"Claude response last-line not JSON: {e}") from e
        approved = bool(parsed.get("approved", False))
        reason = str(parsed.get("reason", ""))
        confidence = parsed.get("confidence")
        if confidence is not None:
            confidence = float(confidence)
        return ConsultDecision(
            approved=approved,
            reason=reason,
            confidence=confidence,
            source="claude",
            latency_ms=latency_ms,
        )

    @staticmethod
    def _make_fallback(
        *, source: str, reason: str, fallback_choice: str, latency_ms: int
    ) -> ConsultDecision:
        approved = fallback_choice == "approve"
        return ConsultDecision(
            approved=approved,
            reason=reason,
            confidence=None,
            source=source,
            latency_ms=latency_ms,
        )

    @staticmethod
    def _make_disabled_decision() -> ConsultDecision:
        return ConsultDecision(
            approved=True,
            reason="Claude consults disabled in strategy config",
            confidence=None,
            source="fallback_disabled",
            latency_ms=0,
        )

    def _emit_audit(
        self,
        *,
        instance_id: str,
        strategy_id: str,
        setup_hash: str,
        decision: ConsultDecision,
    ) -> None:
        """Publish logs.audit with prompt_hash + decision + latency only.
        Full prompt + response stay in cache.db (sensitive content).
        """
        if self._publish_audit is None:
            return
        try:
            self._publish_audit(
                "logs.audit",
                {
                    "action_category": "system",
                    "action_type": "CLAUDE_CONSULT",
                    "severity": "info",
                    "actor": "claude-consult-runner",
                    "target": instance_id,
                    "context_json": {
                        "strategy_id": strategy_id,
                        "setup_hash": setup_hash,
                        "approved": decision.approved,
                        "source": decision.source,
                        "latency_ms": decision.latency_ms,
                        "confidence": decision.confidence,
                    },
                },
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("Consult audit emit failed: %s", e)
