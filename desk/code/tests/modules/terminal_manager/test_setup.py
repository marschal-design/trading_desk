"""Tests for the MT5 terminal setup (locate / clone / download / verify)."""

from __future__ import annotations

from pathlib import Path

import pytest

import setup_core as msetup
from modules.terminal_manager.terminal_paths import (
    ACCOUNT_IDS,
    mt5_home,
)


def _make_source(tmp_path: Path) -> Path:
    src = tmp_path / "source"
    src.mkdir()
    (src / msetup.EXE_NAME).write_text("fake exe")
    (src / "terminal.dll").write_text("fake dll")
    return src


def _targets(tmp_path: Path, n: int = 3) -> list[msetup.TerminalTarget]:
    return [
        msetup.TerminalTarget(
            account_id=f"test_{i}",
            folder=tmp_path / f"term{i}",
            exe=tmp_path / f"term{i}" / msetup.EXE_NAME,
        )
        for i in range(n)
    ]


class TestCanonicalTargets:
    def test_8_targets(self) -> None:
        targets = msetup.canonical_targets()
        assert len(targets) == 8
        assert [t.account_id for t in targets] == list(ACCOUNT_IDS)

    def test_folder_is_exe_parent(self) -> None:
        for t in msetup.canonical_targets():
            assert t.folder == t.exe.parent

    def test_targets_live_under_mt5_home(self) -> None:
        base = mt5_home()
        for t in msetup.canonical_targets():
            assert t.folder.parent == base
            assert t.folder.name == t.account_id


class TestMt5HomeResolution:
    def test_env_var_wins(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DESK_MT5_HOME", str(tmp_path / "env"))
        assert mt5_home() == tmp_path / "env"

    def test_config_file_wins_over_default(self, tmp_path: Path, monkeypatch) -> None:
        import modules.terminal_manager.terminal_paths as tp

        monkeypatch.delenv("DESK_MT5_HOME", raising=False)
        monkeypatch.setattr(tp, "_HOME_CONFIG", tmp_path / "mt5_home.cfg")
        chosen = tmp_path / "configured"
        msetup.set_mt5_home(chosen)
        assert mt5_home() == chosen.resolve()

    def test_set_mt5_home_creates_dir(self, tmp_path: Path, monkeypatch) -> None:
        import modules.terminal_manager.terminal_paths as tp

        monkeypatch.delenv("DESK_MT5_HOME", raising=False)
        monkeypatch.setattr(tp, "_HOME_CONFIG", tmp_path / "mt5_home.cfg")
        chosen = tmp_path / "sub" / "terminals"
        msetup.set_mt5_home(chosen)
        assert chosen.is_dir()


class TestCheckDependencies:
    def test_reports_python_ok(self) -> None:
        deps = msetup.check_dependencies()
        assert deps["python"]["ok"] is True
        assert "version" in deps["python"]

    def test_has_expected_keys(self) -> None:
        deps = msetup.check_dependencies()
        for key in ("python", "uv", "pip", "git", "node", "mt5_python_package"):
            assert key in deps


class TestIsValidSource:
    def test_valid(self, tmp_path: Path) -> None:
        assert msetup.is_valid_source(_make_source(tmp_path))

    def test_invalid_empty(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        assert not msetup.is_valid_source(empty)

    def test_invalid_missing(self, tmp_path: Path) -> None:
        assert not msetup.is_valid_source(tmp_path / "does-not-exist")


class TestFindExistingSource:
    def test_finds_installed(self, tmp_path: Path, monkeypatch) -> None:
        src = _make_source(tmp_path)
        monkeypatch.setattr(msetup, "COMMON_INSTALL_DIRS", (str(src),))
        assert msetup.find_existing_mt5_source() == src

    def test_none_when_absent(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(msetup, "COMMON_INSTALL_DIRS", (str(tmp_path / "nope"),))
        assert msetup.find_existing_mt5_source() is None


class TestClone:
    def test_clone_all_creates_each(self, tmp_path: Path) -> None:
        src = _make_source(tmp_path)
        targets = _targets(tmp_path)
        result = msetup.clone_all(src, targets=targets)
        assert result == targets
        for t in targets:
            assert t.exists

    def test_idempotent_skip_existing(self, tmp_path: Path) -> None:
        src = _make_source(tmp_path)
        targets = _targets(tmp_path, n=1)
        msetup.clone_all(src, targets=targets)
        first_mtime = targets[0].exe.stat().st_mtime_ns
        msetup.clone_all(src, targets=targets)
        assert targets[0].exe.stat().st_mtime_ns == first_mtime  # untouched

    def test_overwrite_replaces(self, tmp_path: Path) -> None:
        src = _make_source(tmp_path)
        targets = _targets(tmp_path, n=1)
        msetup.clone_all(src, targets=targets)
        # mutate the target, then overwrite from source
        targets[0].exe.write_text("changed")
        msetup.clone_all(src, targets=targets, overwrite=True)
        assert targets[0].exe.read_text() == "fake exe"

    def test_invalid_source_raises(self, tmp_path: Path) -> None:
        with pytest.raises(msetup.SetupError):
            msetup.clone_all(tmp_path / "nope", targets=_targets(tmp_path))

    def test_folder_exists_no_exe_raises(self, tmp_path: Path) -> None:
        src = _make_source(tmp_path)
        target = _targets(tmp_path, n=1)[0]
        target.folder.mkdir()  # exists but no exe
        with pytest.raises(msetup.SetupError):
            msetup.clone_one(src, target)


class TestMissingTargets:
    def test_all_missing_initially(self, tmp_path: Path) -> None:
        targets = _targets(tmp_path)
        assert msetup.missing_targets(targets) == targets

    def test_none_missing_after_clone(self, tmp_path: Path) -> None:
        src = _make_source(tmp_path)
        targets = _targets(tmp_path)
        msetup.clone_all(src, targets=targets)
        assert msetup.missing_targets(targets) == []


class TestDownload:
    def test_download_success(self, tmp_path: Path, monkeypatch) -> None:
        dest = tmp_path / "mt5setup.exe"

        def fake_download(url, out, *, timeout_s, on_progress):
            out.write_bytes(b"installer-bytes")
            if on_progress:
                on_progress(15, 15)

        monkeypatch.setattr(msetup, "_download_one", fake_download)
        result = msetup.download_mt5_setup(dest)
        assert result == dest
        assert dest.read_bytes() == b"installer-bytes"

    def test_download_fallback_and_raise(self, tmp_path: Path, monkeypatch) -> None:
        dest = tmp_path / "mt5setup.exe"
        attempts: list[str] = []

        def failing(url, out, *, timeout_s, on_progress):
            attempts.append(url)
            raise OSError("down")

        monkeypatch.setattr(msetup, "_download_one", failing)
        with pytest.raises(msetup.SetupError):
            msetup.download_mt5_setup(dest, urls=("https://a", "https://b"))
        assert attempts == ["https://a", "https://b"]
