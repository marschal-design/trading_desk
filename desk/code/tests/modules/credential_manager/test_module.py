"""Tests for CredentialManager module logic (no bus)."""

from __future__ import annotations

import pytest

from db.factory import DBFactory
from modules.credential_manager.crisis_gate import CrisisGate
from modules.credential_manager.module import (
    CredentialAccessDenied,
    CredentialManager,
    ForbiddenKeyError,
)


@pytest.fixture
def manager(tmp_path):
    """Fresh CredentialManager backed by in-memory DB + tmp crisis lock."""
    factory = DBFactory()
    engine = factory.credentials_engine()
    gate = CrisisGate(lock_path=tmp_path / "crisis.lock")
    yield (
        CredentialManager(
            engine=engine,
            crisis_gate=gate,
            allow_dev_shim=True,
        ),
        gate,
    )
    factory.dispose_all()


class TestStoreGet:
    def test_basic_store_get(self, manager) -> None:
        mgr, _ = manager
        secret = b"super-secret-token"
        cid = mgr.store("telegram_bot_token", secret)
        assert isinstance(cid, int)
        retrieved = mgr.get("telegram_bot_token")
        assert retrieved == secret

    def test_unicode_secret(self, manager) -> None:
        mgr, _ = manager
        secret = "🔒 secret".encode()
        mgr.store("test_key", secret)
        assert mgr.get("test_key") == secret

    def test_get_missing_raises_key_error(self, manager) -> None:
        mgr, _ = manager
        with pytest.raises(KeyError):
            mgr.get("nonexistent_key")

    def test_store_replaces_active(self, manager) -> None:
        """Storing a new credential should demote the old active one to revoked."""
        mgr, _ = manager
        cid1 = mgr.store("rotating_key", b"v1")
        cid2 = mgr.store("rotating_key", b"v2")
        assert cid1 != cid2
        # The active credential is now v2
        assert mgr.get("rotating_key") == b"v2"

    def test_revoke_clears_active(self, manager) -> None:
        mgr, _ = manager
        mgr.store("revoke_me", b"data")
        count = mgr.revoke("revoke_me")
        assert count == 1
        assert mgr.has_active("revoke_me") is False
        with pytest.raises(KeyError):
            mgr.get("revoke_me")


class TestCrisisGate:
    def test_get_denied_when_locked(self, manager) -> None:
        mgr, gate = manager
        mgr.store("guarded_key", b"secret")
        gate.lock_for_test()
        with pytest.raises(CredentialAccessDenied):
            mgr.get("guarded_key")

    def test_get_works_after_unlock(self, manager) -> None:
        mgr, gate = manager
        mgr.store("guarded_key", b"secret")
        gate.lock_for_test()
        gate.unlock_for_test()
        assert mgr.get("guarded_key") == b"secret"

    def test_store_not_blocked_by_crisis(self, manager) -> None:
        """Doctrine: crisis blocks GET (so winglets can't act). Store is
        the user setting up credentials — fine to allow during crisis."""
        mgr, gate = manager
        gate.lock_for_test()
        cid = mgr.store("setup_key", b"data")
        assert cid > 0

    def test_has_active_does_not_trigger_denied(self, manager) -> None:
        """has_active is an inventory probe, not a credential read.
        Should NOT raise on crisis lock.
        """
        mgr, gate = manager
        mgr.store("inventory_check", b"x")
        gate.lock_for_test()
        # Probe should still work
        assert mgr.has_active("inventory_check") is True


class TestForbiddenKeys:
    def test_claude_prefix_store_rejected(self, manager) -> None:
        mgr, _ = manager
        with pytest.raises(ForbiddenKeyError):
            mgr.store("claude_api_key", b"x")

    def test_claude_prefix_get_rejected(self, manager) -> None:
        mgr, _ = manager
        with pytest.raises(ForbiddenKeyError):
            mgr.get("claude_session_token")

    def test_legitimate_keys_allowed(self, manager) -> None:
        mgr, _ = manager
        mgr.store("mt5_pass_demo1", b"x")
        mgr.store("telegram_bot_token", b"y")
        mgr.store("ic_markets_login", b"z")
        # No exception
