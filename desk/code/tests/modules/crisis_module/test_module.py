"""Tests for CrisisModule + lockfile."""

from __future__ import annotations

from modules.crisis_module.lockfile import CrisisLockfile
from modules.crisis_module.modes import (
    CrisisMode,
    mode_closes_positions,
    mode_writes_lockfile,
)
from modules.crisis_module.module import CrisisModule

# ---------- CrisisMode ----------


class TestCrisisMode:
    def test_kill_all_closes_does_not_lock(self) -> None:
        assert mode_closes_positions(CrisisMode.KILL_ALL) is True
        assert mode_writes_lockfile(CrisisMode.KILL_ALL) is False

    def test_kick_credentials_locks_does_not_close(self) -> None:
        assert mode_closes_positions(CrisisMode.KICK_CREDENTIALS) is False
        assert mode_writes_lockfile(CrisisMode.KICK_CREDENTIALS) is True

    def test_nuclear_does_both(self) -> None:
        assert mode_closes_positions(CrisisMode.NUCLEAR) is True
        assert mode_writes_lockfile(CrisisMode.NUCLEAR) is True


# ---------- CrisisLockfile ----------


class TestCrisisLockfile:
    def test_write_creates_file(self, tmp_path) -> None:
        lf = CrisisLockfile(tmp_path / "crisis.lock")
        assert lf.exists() is False
        lf.write(mode=CrisisMode.KICK_CREDENTIALS, reason="test")
        assert lf.exists() is True

    def test_write_metadata_readable(self, tmp_path) -> None:
        lf = CrisisLockfile(tmp_path / "crisis.lock")
        lf.write(mode=CrisisMode.NUCLEAR, reason="DD breach")
        meta = lf.read_metadata()
        assert meta is not None
        assert meta["mode"] == "nuclear"
        assert meta["reason"] == "DD breach"
        assert "ts_utc" in meta

    def test_clear_removes_file(self, tmp_path) -> None:
        lf = CrisisLockfile(tmp_path / "crisis.lock")
        lf.write(mode=CrisisMode.KILL_ALL, reason="x")
        # KILL_ALL doesn't normally write, but we test the lockfile primitive
        lf.write(mode=CrisisMode.KICK_CREDENTIALS, reason="x")
        lf.clear()
        assert lf.exists() is False

    def test_atomic_write(self, tmp_path) -> None:
        """tmp file gets renamed; .tmp shouldn't linger after success."""
        lf = CrisisLockfile(tmp_path / "crisis.lock")
        lf.write(mode=CrisisMode.NUCLEAR, reason="x")
        assert (tmp_path / "crisis.lock").exists()
        assert not (tmp_path / "crisis.tmp").exists()

    def test_corrupted_lockfile_metadata_safe(self, tmp_path) -> None:
        path = tmp_path / "crisis.lock"
        path.write_text("not valid json {{{")
        lf = CrisisLockfile(path)
        meta = lf.read_metadata()
        # Returns sentinel rather than raising
        assert meta is not None
        assert meta.get("reason") == "unparseable lockfile"


# ---------- CrisisModule ----------


class TestCrisisActivation:
    def test_kick_credentials_writes_lockfile(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        result = cm.activate(mode=CrisisMode.KICK_CREDENTIALS, reason="test")
        assert result.lockfile_written is True
        assert result.force_close_required is False
        assert cm.is_active() is True

    def test_kill_all_does_not_write_lockfile(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        result = cm.activate(mode=CrisisMode.KILL_ALL, reason="test")
        assert result.lockfile_written is False
        assert result.force_close_required is True
        assert cm.is_active() is False  # no lockfile = no active state

    def test_nuclear_does_both(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        result = cm.activate(mode=CrisisMode.NUCLEAR, reason="test")
        assert result.lockfile_written is True
        assert result.force_close_required is True
        assert cm.is_active() is True

    def test_activate_idempotent_for_kick(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        cm.activate(mode=CrisisMode.KICK_CREDENTIALS, reason="first")
        cm.activate(mode=CrisisMode.KICK_CREDENTIALS, reason="second")
        # Lockfile should reflect the latest reason
        meta = cm.lockfile.read_metadata()
        assert meta["reason"] == "second"


class TestCrisisClear:
    def test_clear_removes_lockfile(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        cm.activate(mode=CrisisMode.NUCLEAR, reason="x")
        meta = cm.clear()
        assert meta is not None
        assert meta["mode"] == "nuclear"
        assert cm.is_active() is False

    def test_clear_with_no_lock_returns_none(self, tmp_path) -> None:
        cm = CrisisModule(lock_path=tmp_path / "crisis.lock")
        meta = cm.clear()
        assert meta is None


class TestPersistenceAcrossInstances:
    """Doctrine: crisis.lock survives module restart. Two CrisisModule
    instances with same path should both see lockfile.
    """

    def test_two_instances_share_state_via_file(self, tmp_path) -> None:
        path = tmp_path / "crisis.lock"
        cm_a = CrisisModule(lock_path=path)
        cm_a.activate(mode=CrisisMode.KICK_CREDENTIALS, reason="x")
        # Imagine cm_a process dies + new process boots cm_b
        cm_b = CrisisModule(lock_path=path)
        assert cm_b.is_active() is True
