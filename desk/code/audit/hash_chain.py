"""SHA256 hash-chain helpers for tamper-evident audit log. Doctrine §13.3.

Each audit entry stores `prev_hash = SHA256(canonical_json(previous_entry))`.
A break in the chain reveals tampering. Verification iterates the entire
chain and rebuilds hashes to compare against stored values.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

# The bytes used as the "previous hash" for the very first entry of a chain.
# 32 hex chars of zeros = SHA256 of nothing in our convention.
GENESIS_PREV_HASH: str = "0" * 64


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Deterministic JSON serialization for hashing.

    Sorted keys, no whitespace, ensure_ascii=False (UTF-8). The hash is
    computed over the result of this function — so any change to the
    serializer is a breaking change to existing chains.
    """
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def _json_default(obj: Any) -> Any:
    """Fallback for types JSON doesn't natively serialize.

    We keep this conservative — extend only when a real audit field needs it.
    Datetime: ISO 8601 string. Set: sorted list. Other: stringify (warns
    via TypeError if truly non-serializable; we don't catch).
    """
    from datetime import date, datetime

    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, set):
        return sorted(obj)
    if isinstance(obj, bytes):
        return obj.hex()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def compute_chain_hash(entry_payload: Mapping[str, Any]) -> str:
    """SHA256 of canonical_json(entry_payload), as 64 hex chars."""
    encoded = canonical_json(entry_payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_chain(
    entries: Iterable[Mapping[str, Any]],
    *,
    prev_hash_field: str = "prev_hash",
    payload_excludes_prev_hash: bool = True,
) -> tuple[bool, int | None, str]:
    """Walk a chain of entries and verify each entry's prev_hash links to the
    canonical hash of the previous entry's payload.

    Args:
      entries: ordered iterable of entry dicts. Each must have a `prev_hash`.
      prev_hash_field: the dict key holding the linking hash.
      payload_excludes_prev_hash: when computing the canonical hash of an
          entry, exclude the prev_hash field itself (otherwise we'd be
          hashing a self-referential structure).

    Returns:
      (ok, broken_index, reason)
        ok = True → chain integrity intact.
        ok = False → broken_index points to the first faulty entry,
                     reason explains what went wrong.
    """
    expected_prev = GENESIS_PREV_HASH
    for idx, entry in enumerate(entries):
        if prev_hash_field not in entry:
            return False, idx, f"entry {idx} missing {prev_hash_field!r}"
        if entry[prev_hash_field] != expected_prev:
            return (
                False,
                idx,
                f"entry {idx} prev_hash mismatch: "
                f"got {entry[prev_hash_field]!r}, expected {expected_prev!r}",
            )
        # compute the hash that the NEXT entry should reference
        if payload_excludes_prev_hash:
            payload_for_hash = {k: v for k, v in entry.items() if k != prev_hash_field}
        else:
            payload_for_hash = dict(entry)
        expected_prev = compute_chain_hash(payload_for_hash)
    return True, None, "ok"
