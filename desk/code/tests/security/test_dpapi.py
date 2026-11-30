"""Tests for security.dpapi — encrypt/decrypt round-trip + dev shim. Doctrine §12.7."""

from __future__ import annotations

import sys

import pytest

from security.dpapi import DPAPIError, decrypt, encrypt, is_windows


class TestRoundTrip:
    """Use dev shim on non-Windows; real DPAPI on Windows."""

    def test_round_trip_ascii(self) -> None:
        plaintext = b"hello world"
        ct = encrypt(plaintext, allow_dev_shim=True)
        assert ct != plaintext
        pt = decrypt(ct, allow_dev_shim=True)
        assert pt == plaintext

    def test_round_trip_unicode_bytes(self) -> None:
        plaintext = "Stijn 🎯 🤖".encode()
        ct = encrypt(plaintext, allow_dev_shim=True)
        pt = decrypt(ct, allow_dev_shim=True)
        assert pt == plaintext

    def test_round_trip_empty(self) -> None:
        ct = encrypt(b"", allow_dev_shim=True)
        pt = decrypt(ct, allow_dev_shim=True)
        assert pt == b""

    def test_round_trip_binary(self) -> None:
        plaintext = bytes(range(256))
        ct = encrypt(plaintext, allow_dev_shim=True)
        pt = decrypt(ct, allow_dev_shim=True)
        assert pt == plaintext

    def test_ciphertext_differs_from_plaintext(self) -> None:
        plaintext = b"sensitive secret"
        ct = encrypt(plaintext, allow_dev_shim=True)
        # Even XOR shim should mangle this
        assert ct != plaintext


class TestDevShimGuard:
    @pytest.mark.skipif(is_windows(), reason="non-Windows guard test")
    def test_no_shim_flag_raises_on_non_windows(self) -> None:
        with pytest.raises(DPAPIError) as exc_info:
            encrypt(b"data")
        assert "Windows-only" in str(exc_info.value)

    @pytest.mark.skipif(is_windows(), reason="non-Windows guard test")
    def test_decrypt_no_shim_flag_raises_on_non_windows(self) -> None:
        with pytest.raises(DPAPIError):
            decrypt(b"data")


class TestPlatformDetection:
    def test_is_windows_matches_sys_platform(self) -> None:
        assert is_windows() == (sys.platform == "win32")


@pytest.mark.skipif(not is_windows(), reason="real DPAPI test (Windows only)")
class TestRealDPAPI:
    """These tests exercise actual Windows DPAPI. Skipped on non-Windows."""

    def test_real_round_trip(self) -> None:
        plaintext = b"production-grade-secret"
        ct = encrypt(plaintext)  # real DPAPI, no shim
        assert ct != plaintext
        pt = decrypt(ct)
        assert pt == plaintext

    def test_real_round_trip_long(self) -> None:
        plaintext = b"X" * 10_000
        ct = encrypt(plaintext)
        pt = decrypt(ct)
        assert pt == plaintext

    def test_corrupted_ciphertext_fails_safely(self) -> None:
        plaintext = b"foo"
        ct = encrypt(plaintext)
        corrupted = ct[: len(ct) // 2] + b"\x00" * (len(ct) // 2)
        with pytest.raises(DPAPIError):
            decrypt(corrupted)
