"""credentials.db schema. Doctrine §13.3, §15.4.

Multi-key support per credential (status active/pending/revoked) so we
can rotate keys without downtime. Doctrine §12.2 (rotation) is API-path
opt-in only, but the SCHEMA supports it for future use; CLI-path simply
keeps one active row per key_name.

Encrypted blobs are stored as BLOB columns. Decryption happens at
runtime via security.dpapi.decrypt; resolved values stay in memory only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal


class CredentialStatus(StrEnum):
    ACTIVE = "active"
    PENDING = "pending"  # newly added, not yet validated
    REVOKED = "revoked"


# String constants for callers who want literal-typed values (avoids
# importing the enum class everywhere)
CREDENTIAL_STATUS_ACTIVE: Literal["active"] = "active"
CREDENTIAL_STATUS_PENDING: Literal["pending"] = "pending"
CREDENTIAL_STATUS_REVOKED: Literal["revoked"] = "revoked"


class CredentialRow:
    """In-memory representation of one credentials.db row.

    SQLAlchemy declarative version lives in db/models/credentials.py
    (built in Phase 0 db sub-section). This class is the bare row wrapper
    used by the credentials manager when working with raw bytes.
    """

    __slots__ = (
        "credential_id",
        "key_name",
        "encrypted_blob",
        "created_at",
        "last_used",
        "status",
    )

    def __init__(
        self,
        *,
        credential_id: int | None,
        key_name: str,
        encrypted_blob: bytes,
        status: CredentialStatus = CredentialStatus.ACTIVE,
        created_at: datetime | None = None,
        last_used: datetime | None = None,
    ) -> None:
        self.credential_id = credential_id
        self.key_name = key_name
        self.encrypted_blob = encrypted_blob
        self.status = status
        self.created_at = created_at or datetime.now(tz=UTC)
        self.last_used = last_used

    def __repr__(self) -> str:
        # Never expose blob in repr
        return (
            f"CredentialRow(id={self.credential_id}, key_name={self.key_name!r}, "
            f"status={self.status.value}, blob_size={len(self.encrypted_blob)})"
        )
