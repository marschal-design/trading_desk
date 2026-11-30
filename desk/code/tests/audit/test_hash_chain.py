"""Tests for audit.hash_chain. Doctrine §13.3 — tamper-evident chain."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from audit.hash_chain import (
    GENESIS_PREV_HASH,
    canonical_json,
    compute_chain_hash,
    verify_chain,
)

# ---------- canonical_json ----------


class TestCanonicalJSON:
    def test_sorts_keys(self) -> None:
        a = canonical_json({"b": 1, "a": 2})
        b = canonical_json({"a": 2, "b": 1})
        assert a == b == '{"a":2,"b":1}'

    def test_no_whitespace(self) -> None:
        assert canonical_json({"x": 1, "y": [2, 3]}) == '{"x":1,"y":[2,3]}'

    def test_serializes_datetime(self) -> None:
        dt = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
        out = canonical_json({"t": dt})
        assert "2026-05-08T12:00:00+00:00" in out

    def test_serializes_date(self) -> None:
        out = canonical_json({"d": date(2026, 5, 8)})
        assert '"d":"2026-05-08"' in out

    def test_serializes_set_as_sorted_list(self) -> None:
        out = canonical_json({"s": {3, 1, 2}})
        assert out == '{"s":[1,2,3]}'

    def test_serializes_bytes_as_hex(self) -> None:
        out = canonical_json({"b": b"\x00\xff"})
        assert '"b":"00ff"' in out

    def test_unicode_preserved(self) -> None:
        out = canonical_json({"name": "Stijn"})
        assert "Stijn" in out  # ensure_ascii=False keeps it readable

    def test_unsupported_type_raises(self) -> None:
        with pytest.raises(TypeError):
            canonical_json({"x": object()})


# ---------- compute_chain_hash ----------


class TestComputeChainHash:
    def test_returns_64_hex_chars(self) -> None:
        h = compute_chain_hash({"a": 1})
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)

    def test_deterministic(self) -> None:
        a = compute_chain_hash({"a": 1, "b": 2})
        b = compute_chain_hash({"b": 2, "a": 1})
        assert a == b

    def test_different_payloads_different_hashes(self) -> None:
        assert compute_chain_hash({"a": 1}) != compute_chain_hash({"a": 2})

    def test_genesis_hash_is_zeros(self) -> None:
        assert GENESIS_PREV_HASH == "0" * 64


# ---------- verify_chain ----------


def _entry(content: dict, prev: str) -> dict:
    """Build a simple chain entry for testing."""
    return {**content, "prev_hash": prev}


def _build_chain(content_seq: list[dict]) -> list[dict]:
    """Construct a properly-linked chain from a sequence of content dicts."""
    chain: list[dict] = []
    prev = GENESIS_PREV_HASH
    for content in content_seq:
        entry = {**content, "prev_hash": prev}
        chain.append(entry)
        # what the NEXT entry should reference
        prev = compute_chain_hash({k: v for k, v in entry.items() if k != "prev_hash"})
    return chain


class TestVerifyChain:
    def test_empty_chain_ok(self) -> None:
        ok, idx, reason = verify_chain([])
        assert ok is True
        assert idx is None

    def test_single_genesis_entry_ok(self) -> None:
        chain = _build_chain([{"action": "boot"}])
        ok, idx, reason = verify_chain(chain)
        assert ok is True

    def test_long_valid_chain(self) -> None:
        chain = _build_chain([{"action": f"step-{i}"} for i in range(20)])
        ok, idx, reason = verify_chain(chain)
        assert ok is True

    def test_genesis_with_wrong_prev_hash_fails(self) -> None:
        chain = [{"action": "boot", "prev_hash": "deadbeef" * 8}]
        ok, idx, reason = verify_chain(chain)
        assert ok is False
        assert idx == 0

    def test_tampered_middle_entry_detected(self) -> None:
        chain = _build_chain([{"action": f"step-{i}"} for i in range(5)])
        # Tamper entry index 2's content (without recomputing hashes)
        chain[2]["action"] = "TAMPERED"
        ok, idx, reason = verify_chain(chain)
        assert ok is False
        # The break appears at index 3 (which references the now-stale hash of #2)
        assert idx == 3
        assert "prev_hash mismatch" in reason

    def test_missing_prev_hash_field_detected(self) -> None:
        chain = _build_chain([{"action": "boot"}])
        del chain[0]["prev_hash"]
        ok, idx, reason = verify_chain(chain)
        assert ok is False
        assert idx == 0
        assert "missing" in reason

    def test_inserted_entry_breaks_chain(self) -> None:
        chain = _build_chain([{"action": f"step-{i}"} for i in range(5)])
        # Insert a fake entry between 2 and 3 with a forged prev_hash
        forged = {"action": "INJECTED", "prev_hash": "1" * 64}
        chain.insert(3, forged)
        ok, idx, reason = verify_chain(chain)
        assert ok is False
        assert idx == 3

    def test_reordered_entries_break_chain(self) -> None:
        chain = _build_chain([{"action": f"step-{i}"} for i in range(5)])
        chain[2], chain[3] = chain[3], chain[2]
        ok, idx, reason = verify_chain(chain)
        assert ok is False

    def test_chain_with_mixed_payload_types(self) -> None:
        """Realistic content: timestamps, nested dicts, lists."""
        content = [
            {"action": "trade", "details": {"size": 1.5, "side": "buy"}},
            {"action": "audit_check", "passed": True, "tags": ["safety", "compliance"]},
            {"action": "config_change", "diff": {"risk_pct": [1.0, 0.75]}},
        ]
        chain = _build_chain(content)
        ok, idx, reason = verify_chain(chain)
        assert ok is True
