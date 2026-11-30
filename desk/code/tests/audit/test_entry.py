"""Tests for audit.entry — AuditEntry Pydantic model + chain integration."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from audit.entry import ActionCategory, Actor, AuditEntry, AuditSeverity
from audit.hash_chain import GENESIS_PREV_HASH, compute_chain_hash, verify_chain


def _build_entry(
    action_type: str = "test",
    *,
    prev_hash: str = GENESIS_PREV_HASH,
    correlation_id: str | None = None,
) -> AuditEntry:
    return AuditEntry(
        action_category=ActionCategory.SYSTEM,
        action_type=action_type,
        severity=AuditSeverity.INFO,
        actor=Actor.SYSTEM,
        prev_hash=prev_hash,
        correlation_id=correlation_id,
    )


class TestAuditEntryConstruction:
    def test_basic_entry(self) -> None:
        e = _build_entry()
        assert e.action_category is ActionCategory.SYSTEM
        assert e.severity is AuditSeverity.INFO
        assert e.actor is Actor.SYSTEM
        assert e.target is None
        assert e.context_json == {}

    def test_immutable(self) -> None:
        e = _build_entry()
        with pytest.raises(Exception):  # noqa: B017 — frozen-model violation; type varies by Pydantic version  # Pydantic ValidationError or TypeError
            e.action_type = "changed"  # type: ignore[misc]

    def test_default_timestamp_utc(self) -> None:
        e = _build_entry()
        assert e.ts_utc.tzinfo is not None
        assert e.ts_utc.utcoffset().total_seconds() == 0  # type: ignore[union-attr]

    def test_explicit_timestamp(self) -> None:
        ts = datetime(2026, 5, 8, 10, 30, tzinfo=UTC)
        e = AuditEntry(
            ts_utc=ts,
            action_category=ActionCategory.TRADE,
            action_type="entry",
            severity=AuditSeverity.INFO,
            actor=Actor.SYSTEM,
            prev_hash=GENESIS_PREV_HASH,
        )
        assert e.ts_utc == ts


class TestEnumValidation:
    def test_invalid_category_rejected(self) -> None:
        with pytest.raises(Exception):  # noqa: B017 — frozen-model violation; type varies by Pydantic version  # ValidationError
            AuditEntry(
                action_category="not_a_category",  # type: ignore[arg-type]
                action_type="x",
                severity=AuditSeverity.INFO,
                actor=Actor.SYSTEM,
                prev_hash=GENESIS_PREV_HASH,
            )

    def test_invalid_severity_rejected(self) -> None:
        with pytest.raises(Exception):  # noqa: B017 — frozen-model violation; type varies by Pydantic version
            AuditEntry(
                action_category=ActionCategory.SYSTEM,
                action_type="x",
                severity="megacritical",  # type: ignore[arg-type]
                actor=Actor.SYSTEM,
                prev_hash=GENESIS_PREV_HASH,
            )


class TestChainIntegrationWithAuditEntry:
    def test_two_entries_form_valid_chain(self) -> None:
        e1 = _build_entry("first")
        h1 = compute_chain_hash(e1.to_chain_payload())
        e2 = _build_entry("second", prev_hash=h1)

        chain = [e1.model_dump(mode="json"), e2.model_dump(mode="json")]
        ok, idx, _ = verify_chain(chain)
        assert ok is True

    def test_chain_with_correlation_id_grouping(self) -> None:
        """Per-consult triple shares one correlation_id (doctrine §13.3)."""
        cid = "consult-uuid-abc"
        e_request = _build_entry("CONSULT_REQUEST", correlation_id=cid)
        h1 = compute_chain_hash(e_request.to_chain_payload())
        e_response = _build_entry("CONSULT_RESPONSE", prev_hash=h1, correlation_id=cid)
        h2 = compute_chain_hash(e_response.to_chain_payload())
        e_action = _build_entry("CONSULT_ACTION_EXECUTED", prev_hash=h2, correlation_id=cid)

        chain = [
            e_request.model_dump(mode="json"),
            e_response.model_dump(mode="json"),
            e_action.model_dump(mode="json"),
        ]
        ok, _, _ = verify_chain(chain)
        assert ok is True

        # All three share the correlation_id
        assert all(e["correlation_id"] == cid for e in chain)

    def test_with_prev_hash_helper(self) -> None:
        e1 = _build_entry("first")
        h1 = compute_chain_hash(e1.to_chain_payload())
        e2_template = _build_entry("second", prev_hash=GENESIS_PREV_HASH)
        e2 = e2_template.with_prev_hash(h1)
        assert e2.prev_hash == h1
        # original is unchanged (immutable)
        assert e2_template.prev_hash == GENESIS_PREV_HASH
