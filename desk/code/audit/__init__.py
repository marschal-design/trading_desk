"""Hash-chain audit primitives. Doctrine §13.3."""

from .entry import (
    ActionCategory,
    Actor,
    AuditEntry,
    AuditSeverity,
)
from .hash_chain import canonical_json, compute_chain_hash, verify_chain

__all__ = [
    "ActionCategory",
    "Actor",
    "AuditEntry",
    "AuditSeverity",
    "canonical_json",
    "compute_chain_hash",
    "verify_chain",
]
