"""Tests for security.credentials_db — CredentialRow + status enum."""

from __future__ import annotations

from datetime import UTC, datetime

from security.credentials_db import (
    CREDENTIAL_STATUS_ACTIVE,
    CREDENTIAL_STATUS_PENDING,
    CREDENTIAL_STATUS_REVOKED,
    CredentialRow,
    CredentialStatus,
)


class TestCredentialStatus:
    def test_three_status_values(self) -> None:
        assert CredentialStatus.ACTIVE.value == "active"
        assert CredentialStatus.PENDING.value == "pending"
        assert CredentialStatus.REVOKED.value == "revoked"

    def test_string_constants_match_enum(self) -> None:
        assert CredentialStatus.ACTIVE.value == CREDENTIAL_STATUS_ACTIVE
        assert CredentialStatus.PENDING.value == CREDENTIAL_STATUS_PENDING
        assert CredentialStatus.REVOKED.value == CREDENTIAL_STATUS_REVOKED


class TestCredentialRow:
    def test_basic_construction(self) -> None:
        row = CredentialRow(
            credential_id=None,
            key_name="mt5_login_demo1",
            encrypted_blob=b"\x01\x02\x03",
        )
        assert row.key_name == "mt5_login_demo1"
        assert row.status is CredentialStatus.ACTIVE
        assert row.encrypted_blob == b"\x01\x02\x03"
        assert row.created_at.tzinfo is not None  # UTC default

    def test_explicit_status(self) -> None:
        row = CredentialRow(
            credential_id=42,
            key_name="x",
            encrypted_blob=b"y",
            status=CredentialStatus.PENDING,
        )
        assert row.status is CredentialStatus.PENDING

    def test_repr_does_not_leak_blob(self) -> None:
        row = CredentialRow(
            credential_id=1,
            key_name="secret_key",
            encrypted_blob=b"super-sensitive-bytes-do-not-print",
        )
        r = repr(row)
        assert "super-sensitive" not in r
        assert "do-not-print" not in r
        assert "blob_size=" in r  # only size leaked, which is fine
        assert "secret_key" in r  # key name is OK to log

    def test_explicit_timestamps(self) -> None:
        ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
        row = CredentialRow(
            credential_id=1,
            key_name="x",
            encrypted_blob=b"y",
            created_at=ts,
            last_used=ts,
        )
        assert row.created_at == ts
        assert row.last_used == ts
