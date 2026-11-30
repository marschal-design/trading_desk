"""CredentialManager — store + retrieve DPAPI-encrypted secrets.

Doctrine §15.4 + §13. Crisis-lock gate on every retrieval. NO Claude
credentials stored (CLI-path uses user's own `claude /login`).

Multi-key schema is in place (status active/pending/revoked) but for
MVP we have one ACTIVE row per key_name. Rotation logic is a Phase
12.2 future feature (API path opt-in only).
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from db.models.credentials import Credential
from errors.taxonomy import SafetyCriticalError
from security.credentials_db import CredentialStatus
from security.dpapi import decrypt, encrypt

from .crisis_gate import CrisisGate

# Reserved key prefixes that are NEVER allowed in credential storage.
# Doctrine: zero credential management for Claude (CLI-path).
_FORBIDDEN_KEY_PREFIXES: Final[tuple[str, ...]] = ("claude_",)


class CredentialAccessDenied(SafetyCriticalError):
    """Raised when credential access is denied (crisis lock active)."""


class ForbiddenKeyError(SafetyCriticalError):
    """Raised when a caller attempts to store/retrieve a forbidden key."""


class CredentialManager:
    """Module logic. Wraps DB + DPAPI + crisis gate.

    Designed to be subclassed/wrapped by CredentialManagerWinglet which
    handles bus + audit. This class does the storage primitives.
    """

    def __init__(
        self,
        *,
        engine: Engine,
        crisis_gate: CrisisGate | None = None,
        allow_dev_shim: bool = False,
    ) -> None:
        self.engine = engine
        self.crisis_gate = crisis_gate or CrisisGate()
        self._allow_dev_shim = allow_dev_shim

    # ---------- Public API ----------

    def store(self, key_name: str, plaintext: bytes) -> int:
        """Encrypt + insert a credential. Returns the credential_id.

        Marks any previous ACTIVE row for this key_name as REVOKED before
        inserting the new one (so the partial unique index holds).
        """
        self._guard_key(key_name)

        ciphertext = encrypt(plaintext, allow_dev_shim=self._allow_dev_shim)

        with Session(self.engine) as s:
            # Demote any prior active row for this key_name
            for prior in s.scalars(
                select(Credential).where(
                    Credential.key_name == key_name,
                    Credential.status == CredentialStatus.ACTIVE.value,
                )
            ):
                prior.status = CredentialStatus.REVOKED.value
            s.flush()

            row = Credential(
                key_name=key_name,
                encrypted_blob=ciphertext,
                status=CredentialStatus.ACTIVE.value,
            )
            s.add(row)
            s.commit()
            s.refresh(row)
            return row.credential_id

    def get(self, key_name: str) -> bytes:
        """Retrieve decrypted credential bytes for the active key.

        Raises CredentialAccessDenied if crisis.lock is active.
        Raises ForbiddenKeyError on Claude-prefix keys.
        Raises KeyError if no active credential exists for that name.
        """
        self._guard_key(key_name)
        if self.crisis_gate.is_locked():
            raise CredentialAccessDenied(
                "Credential access denied: crisis.lock active",
                context={"key_name": key_name},
            )

        with Session(self.engine) as s:
            row = s.scalars(
                select(Credential).where(
                    Credential.key_name == key_name,
                    Credential.status == CredentialStatus.ACTIVE.value,
                )
            ).first()
            if row is None:
                raise KeyError(f"No active credential for key_name={key_name!r}")
            ciphertext = row.encrypted_blob

        # Decrypt outside the session — keep the secret in memory only briefly
        return decrypt(ciphertext, allow_dev_shim=self._allow_dev_shim)

    def revoke(self, key_name: str) -> int:
        """Mark all matching key_name rows as revoked. Returns count revoked."""
        self._guard_key(key_name)
        with Session(self.engine) as s:
            count = 0
            for row in s.scalars(
                select(Credential).where(
                    Credential.key_name == key_name,
                    Credential.status != CredentialStatus.REVOKED.value,
                )
            ):
                row.status = CredentialStatus.REVOKED.value
                count += 1
            s.commit()
            return count

    def has_active(self, key_name: str) -> bool:
        """Check if an active credential exists. Does NOT touch crisis gate
        (callers use this to probe inventory without triggering DENIED).
        """
        self._guard_key(key_name)
        with Session(self.engine) as s:
            row = s.scalars(
                select(Credential.credential_id).where(
                    Credential.key_name == key_name,
                    Credential.status == CredentialStatus.ACTIVE.value,
                )
            ).first()
            return row is not None

    def list_key_names(self) -> list[str]:
        """Active credential key names (names only, NEVER values). For inventory UI."""
        with Session(self.engine) as s:
            return list(
                s.scalars(
                    select(Credential.key_name)
                    .where(Credential.status == CredentialStatus.ACTIVE.value)
                    .order_by(Credential.key_name)
                )
            )

    # ---------- Helpers ----------

    @staticmethod
    def _guard_key(key_name: str) -> None:
        for prefix in _FORBIDDEN_KEY_PREFIXES:
            if key_name.startswith(prefix):
                raise ForbiddenKeyError(
                    f"Key name {key_name!r} starts with forbidden prefix {prefix!r}. "
                    "Doctrine: CLI-path stores no Claude credentials.",
                    context={"key_name": key_name, "forbidden_prefix": prefix},
                )
