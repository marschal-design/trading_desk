"""credentials.db schema — encrypted secrets store. Doctrine §13.3."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, Index, Integer, LargeBinary, String, text
from sqlalchemy.orm import Mapped, mapped_column

from db.base import CredentialsBase
from security.credentials_db import CredentialStatus


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class Credential(CredentialsBase):
    """One credential row.

    Multi-key support: same `key_name` may have multiple rows with
    different `status` to support rotation (active → revoked + new pending
    → active). For CLI path / MVP, we typically have one ACTIVE row per
    key_name.

    Encrypted blob is stored as BLOB; decryption happens via
    security.dpapi.decrypt at runtime, never persisted in plaintext.
    """

    __tablename__ = "credentials"

    credential_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key_name: Mapped[str] = mapped_column(String(128), nullable=False)
    encrypted_blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CredentialStatus.ACTIVE.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
    )
    last_used: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    __table_args__ = (
        # Fast lookups on (key_name, status='active')
        Index("ix_credentials_key_name_status", "key_name", "status"),
        # At most ONE active credential per key_name. SQLite supports
        # partial unique indexes via WHERE clause.
        Index(
            "uq_credentials_active_per_key",
            "key_name",
            unique=True,
            sqlite_where=text("status = 'active'"),
        ),
    )

    def __repr__(self) -> str:
        return (
            f"Credential(id={self.credential_id}, key_name={self.key_name!r}, "
            f"status={self.status!r}, blob_size={len(self.encrypted_blob)})"
        )
