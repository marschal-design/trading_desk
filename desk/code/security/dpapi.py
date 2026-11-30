"""Windows DPAPI encrypt/decrypt helpers. Doctrine §12.7.

Machine-bound encryption: cipher is decryptable only on the same Windows
user account on the same machine. NO off-machine recovery — that's by
design (compromise containment).

For non-Windows dev/CI environments we provide a deterministic
non-encrypted shim that mimics the API but only XORs with a constant.
The shim is for tests + dev only and refuses to run in production by
checking an explicit flag.
"""

from __future__ import annotations

import sys

from errors.taxonomy import SafetyCriticalError


class DPAPIError(SafetyCriticalError):
    """DPAPI encrypt/decrypt failure. Machine-bound; cannot recover off-machine."""


_SHIM_XOR_KEY = b"DESK_DEV_SHIM_NOT_FOR_PRODUCTION"


def is_windows() -> bool:
    return sys.platform == "win32"


def encrypt(plaintext: bytes, *, allow_dev_shim: bool = False) -> bytes:
    """Encrypt bytes with DPAPI (Windows) or a dev shim (other OS).

    Args:
      plaintext: bytes to encrypt.
      allow_dev_shim: when True on non-Windows, use the XOR shim. Tests
        only. Production code on non-Windows should never set this.

    Returns:
      Encrypted blob (bytes). Format opaque to caller.
    """
    if is_windows():
        return _dpapi_encrypt(plaintext)
    if allow_dev_shim:
        return _shim_encrypt(plaintext)
    raise DPAPIError(
        "DPAPI is Windows-only. Set allow_dev_shim=True for tests on other OS.",
        context={"platform": sys.platform},
    )


def decrypt(ciphertext: bytes, *, allow_dev_shim: bool = False) -> bytes:
    """Decrypt a DPAPI blob (Windows) or a dev-shim blob."""
    if is_windows():
        return _dpapi_decrypt(ciphertext)
    if allow_dev_shim:
        return _shim_decrypt(ciphertext)
    raise DPAPIError(
        "DPAPI is Windows-only. Set allow_dev_shim=True for tests on other OS.",
        context={"platform": sys.platform},
    )


# ----- Windows DPAPI implementation (pywin32) -----


def _dpapi_encrypt(plaintext: bytes) -> bytes:
    try:
        import win32crypt  # type: ignore[import-not-found]
    except ImportError as e:  # pragma: no cover (Windows-only path)
        raise DPAPIError(
            "win32crypt unavailable. Install pywin32.",
            cause=e,
        ) from e

    try:
        # description, optional entropy, flags. Returns a tuple in older bindings;
        # current pywin32 returns the encrypted blob directly when used with
        # CryptProtectData.
        result = win32crypt.CryptProtectData(
            plaintext,
            "desk-platform credential",  # description (visible in Windows tooling)
            None,  # optional entropy
            None,  # reserved
            None,  # prompt struct
            0,  # flags
        )
        return bytes(result)
    except Exception as e:  # pragma: no cover (Windows-specific)
        raise DPAPIError("DPAPI encrypt failed", cause=e) from e


def _dpapi_decrypt(ciphertext: bytes) -> bytes:
    try:
        import win32crypt  # type: ignore[import-not-found]
    except ImportError as e:  # pragma: no cover
        raise DPAPIError(
            "win32crypt unavailable. Install pywin32.",
            cause=e,
        ) from e

    try:
        # Returns tuple (description, decrypted_bytes)
        _description, plaintext = win32crypt.CryptUnprotectData(
            ciphertext,
            None,  # optional entropy
            None,  # reserved
            None,  # prompt struct
            0,  # flags
        )
        return bytes(plaintext)
    except Exception as e:  # pragma: no cover
        raise DPAPIError(
            "DPAPI decrypt failed (machine-bound; check user/machine).",
            cause=e,
        ) from e


# ----- Dev shim (NOT secure; tests + non-Windows dev only) -----


def _shim_encrypt(plaintext: bytes) -> bytes:
    """XOR with constant key. NOT secure. Tests only."""
    return bytes(b ^ _SHIM_XOR_KEY[i % len(_SHIM_XOR_KEY)] for i, b in enumerate(plaintext))


def _shim_decrypt(ciphertext: bytes) -> bytes:
    # XOR is its own inverse
    return _shim_encrypt(ciphertext)
