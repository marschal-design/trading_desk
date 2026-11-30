"""Windows DPAPI wrapper + credentials storage. Doctrine §12.7, §15.4."""

from .credentials_db import (
    CREDENTIAL_STATUS_ACTIVE,
    CREDENTIAL_STATUS_PENDING,
    CREDENTIAL_STATUS_REVOKED,
    CredentialRow,
    CredentialStatus,
)
from .dpapi import (
    DPAPIError,
    decrypt,
    encrypt,
    is_windows,
)

__all__ = [
    "CREDENTIAL_STATUS_ACTIVE",
    "CREDENTIAL_STATUS_PENDING",
    "CREDENTIAL_STATUS_REVOKED",
    "CredentialRow",
    "CredentialStatus",
    "DPAPIError",
    "decrypt",
    "encrypt",
    "is_windows",
]
