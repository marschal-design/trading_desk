"""Tests for the hardened setup_core surface (node/electron/state/preflight/log)."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

import setup_core as msetup


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------- explicit-home variants ----------


def test_canonical_targets_use_explicit_home(tmp_path: Path) -> None:
    targets = msetup.canonical_targets(tmp_path)
    assert len(targets) == 8
    for target in targets:
        assert target.folder.parent == tmp_path
        assert target.folder.name == target.account_id


def test_missing_targets_with_explicit_home(tmp_path: Path) -> None:
    assert len(msetup.missing_targets(home=tmp_path)) == 8
    first = msetup.canonical_targets(tmp_path)[0]
    _write(first.exe)
    missing = msetup.missing_targets(home=tmp_path)
    assert len(missing) == 7
    assert first not in missing


def test_set_mt5_home_writes_explicit_config(tmp_path: Path) -> None:
    config = tmp_path / "cfg" / "mt5_home.cfg"
    chosen = tmp_path / "terminals"
    resolved = msetup.set_mt5_home(chosen, config_path=config)
    assert resolved == chosen.resolve()
    assert config.read_text(encoding="utf-8") == str(resolved)
    assert chosen.is_dir()


# ---------- credentials / brain selection ----------


def test_has_credentials_and_choose_brain(tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert msetup.has_credentials(state) is False
    assert msetup.choose_brain(state) == "desk_run"

    db = msetup.credentials_db_path(state)
    _write(db, "not-a-real-db")
    assert msetup.has_credentials(state) is True
    assert msetup.choose_brain(state) == "operator"


# ---------- node vendoring ----------


def test_vendored_node_finds_nested_exe(tmp_path: Path) -> None:
    exe = _write(tmp_path / "node" / "node-v1-win-x64" / "node.exe", "node")
    assert msetup._vendored_node(tmp_path) == exe


def test_ensure_node_prefers_existing_vendored_copy(tmp_path: Path, monkeypatch) -> None:
    exe = _write(tmp_path / "node" / "node.exe", "node")

    def explode(*_args, **_kwargs):  # pragma: no cover - must not be called
        raise AssertionError("download must not run when node is already vendored")

    monkeypatch.setattr(msetup.urllib.request, "urlretrieve", explode)
    assert msetup.ensure_node(tmp_path) == exe


def test_vendor_node_extracts_the_zip(tmp_path: Path, monkeypatch) -> None:
    zip_path = tmp_path / "node.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("node-v1-win-x64/node.exe", "node-binary")

    def fake_urlretrieve(_url: str, filename: str) -> None:
        shutil.copy(zip_path, filename)

    monkeypatch.setattr(msetup.urllib.request, "urlretrieve", fake_urlretrieve)
    exe = msetup.vendor_node(tmp_path)
    assert exe.name == "node.exe"
    assert exe.read_text(encoding="utf-8") == "node-binary"


# ---------- electron binary fallback ----------


def _electron_ui(tmp_path: Path, *, with_path_txt: bool) -> Path:
    ui = tmp_path / "ui"
    _write(ui / "node_modules" / "electron" / "package.json", '{"version": "31.0.0"}')
    _write(ui / "node_modules" / "electron" / "dist" / "electron.exe", "exe")
    if with_path_txt:
        _write(ui / "node_modules" / "electron" / "path.txt", "electron.exe")
    return ui


def test_electron_binary_writes_missing_path_txt(tmp_path: Path) -> None:
    ui = _electron_ui(tmp_path, with_path_txt=False)
    msetup._ensure_electron_binary(ui)
    path_txt = ui / "node_modules" / "electron" / "path.txt"
    assert path_txt.read_text(encoding="utf-8") == "electron.exe"


def test_electron_binary_keeps_existing_path_txt(tmp_path: Path) -> None:
    ui = _electron_ui(tmp_path, with_path_txt=True)
    path_txt = ui / "node_modules" / "electron" / "path.txt"
    path_txt.write_text("custom.exe", encoding="utf-8")
    msetup._ensure_electron_binary(ui)
    assert path_txt.read_text(encoding="utf-8") == "custom.exe"


# ---------- npm ci skip / retry ----------


def _ui_dir(tmp_path: Path) -> Path:
    ui = tmp_path / "ui"
    _write(ui / "package.json", "{}")
    _write(ui / "package-lock.json", '{"lock": 1}')
    return ui


def _fake_node(tmp_path: Path) -> Path:
    node = _write(tmp_path / "node" / "node.exe", "node")
    _write(tmp_path / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js", "npm")
    return node


def test_ui_deps_current_requires_matching_stamp(tmp_path: Path) -> None:
    ui = _ui_dir(tmp_path)
    assert msetup.ui_deps_current(ui) is False
    (ui / "node_modules").mkdir()
    (ui / "node_modules" / msetup.UI_LOCK_STAMP).write_text("nope", encoding="utf-8")
    assert msetup.ui_deps_current(ui) is False
    (ui / "node_modules" / msetup.UI_LOCK_STAMP).write_text(
        msetup._lock_hash(ui) or "", encoding="utf-8"
    )
    assert msetup.ui_deps_current(ui) is True


def test_sync_ui_deps_skips_when_already_current(tmp_path: Path, monkeypatch) -> None:
    ui = _ui_dir(tmp_path)
    node = _fake_node(tmp_path)
    (ui / "node_modules").mkdir()
    (ui / "node_modules" / msetup.UI_LOCK_STAMP).write_text(
        msetup._lock_hash(ui) or "", encoding="utf-8"
    )

    def explode(*_args, **_kwargs):  # pragma: no cover - must not be called
        raise AssertionError("npm ci must be skipped when the lock hash matches")

    monkeypatch.setattr(msetup.subprocess, "run", explode)
    messages: list[str] = []
    msetup.sync_ui_deps(node, ui_dir=ui, log=messages.append)
    assert any("skipping" in message for message in messages)


def test_sync_ui_deps_stamps_the_lock_hash(tmp_path: Path, monkeypatch) -> None:
    ui = _ui_dir(tmp_path)
    node = _fake_node(tmp_path)
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = "installed"
        stderr = ""

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return Result()

    monkeypatch.setattr(msetup.subprocess, "run", fake_run)
    msetup.sync_ui_deps(node, ui_dir=ui)
    assert len(calls) == 1
    stamp = ui / "node_modules" / msetup.UI_LOCK_STAMP
    assert stamp.read_text(encoding="utf-8") == msetup._lock_hash(ui)


def test_sync_ui_deps_retries_once_on_busy(tmp_path: Path, monkeypatch) -> None:
    ui = _ui_dir(tmp_path)
    node = _fake_node(tmp_path)
    results = [
        type("R", (), {"returncode": 1, "stdout": "", "stderr": "EBUSY: resource busy"})(),
        type("R", (), {"returncode": 0, "stdout": "ok", "stderr": ""})(),
    ]
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return results.pop(0)

    monkeypatch.setattr(msetup.subprocess, "run", fake_run)
    monkeypatch.setattr(msetup.time, "sleep", lambda _s: None)
    msetup.sync_ui_deps(node, ui_dir=ui)
    assert len(calls) == 2


def test_sync_ui_deps_failure_is_actionable(tmp_path: Path, monkeypatch) -> None:
    ui = _ui_dir(tmp_path)
    node = _fake_node(tmp_path)

    def fake_run(_cmd, **_kwargs):
        return type(
            "R", (), {"returncode": 1, "stdout": "", "stderr": "EPERM: operation rejected"}
        )()

    monkeypatch.setattr(msetup.subprocess, "run", fake_run)
    monkeypatch.setattr(msetup.time, "sleep", lambda _s: None)
    with pytest.raises(msetup.SetupError) as excinfo:
        msetup.sync_ui_deps(node, ui_dir=ui, force=True)
    message = str(excinfo.value)
    assert "npm ci" in message
    assert "close the desk cockpit" in message


# ---------- setup log ----------


def test_setup_log_writes_file_and_keeps_tail(tmp_path: Path) -> None:
    log = msetup.SetupLog(tmp_path / "logs" / "setup.log")
    log.info("hello")
    log.warn("careful")
    log.error("boom")
    text = log.path.read_text(encoding="utf-8")
    assert "hello" in text and "careful" in text and "boom" in text
    assert len(log.tail(2)) == 2
    assert "boom" in log.dump()
    assert "ERROR" in log.dump()


# ---------- preflight ----------


def test_preflight_clean_home_has_no_blocking_issue(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(msetup, "_running_terminal_paths", lambda: [])
    issues = msetup.preflight(tmp_path, min_free_gb=0)
    assert [i for i in issues if i.blocking] == []


def test_preflight_unwritable_home_is_blocking(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(msetup, "_running_terminal_paths", lambda: [])
    blocker = _write(tmp_path / "not-a-folder", "file")
    issues = msetup.preflight(blocker, min_free_gb=0)
    assert any(i.code == "home_not_writable" and i.blocking for i in issues)


def test_preflight_rejects_source_inside_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(msetup, "_running_terminal_paths", lambda: [])
    home = tmp_path / "home"
    source = home / "source"
    _write(source / msetup.EXE_NAME, "exe")
    issues = msetup.preflight(home, source=source, min_free_gb=0)
    assert any(i.code == "source_inside_home" and i.blocking for i in issues)


def test_preflight_reports_running_terminals(tmp_path: Path, monkeypatch) -> None:
    target = msetup.canonical_targets(tmp_path)[0]
    monkeypatch.setattr(msetup, "_running_terminal_paths", lambda: [str(target.exe)])
    issues = msetup.preflight(tmp_path, min_free_gb=0)
    running = [i for i in issues if i.code == "terminals_running"]
    assert running and target.account_id in running[0].message


def test_preflight_network_share_is_a_warning(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(msetup, "_running_terminal_paths", lambda: [])
    monkeypatch.setattr(msetup, "mt5_home", lambda: Path(r"\\server\share\terminals"))
    issues = msetup.preflight(min_free_gb=0)
    share = [i for i in issues if i.code == "network_share"]
    # disk_usage on a fake UNC path may fail; the warning must still be reported.
    assert share and share[0].blocking is False


# ---------- install state ----------


def test_detect_state_and_suggest_mode(tmp_path: Path) -> None:
    code = tmp_path / "code"
    ui = code / "ui"
    _write(ui / "package.json", "{}")
    state = msetup.detect_state(home=tmp_path / "home", code_root=code, state_dir=tmp_path / "st")
    assert state.venv_python is False
    assert state.terminals_present == 0
    assert state.terminals_total == 8
    assert msetup.suggest_mode(state) == "first_install"

    _write(code / ".venv" / "Scripts" / "python.exe", "py")
    (ui / "node_modules").mkdir()
    assert (
        msetup.suggest_mode(msetup.detect_state(home=tmp_path / "home", code_root=code)) == "repair"
    )

    for target in msetup.canonical_targets(tmp_path / "home"):
        _write(target.exe, "exe")
    _write(ui / "node_modules" / "electron" / "dist" / "electron.exe", "exe")
    ready = msetup.detect_state(home=tmp_path / "home", code_root=code)
    assert ready.terminals_complete is True
    assert ready.platform_ready is True
    assert msetup.suggest_mode(ready) == "ready"


# ---------- wait_for_mt5_source ----------


def test_wait_for_mt5_source_returns_found(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "mt5"
    monkeypatch.setattr(msetup, "find_existing_mt5_source", lambda: src)
    assert msetup.wait_for_mt5_source(timeout_s=1.0, poll_s=0.01) == src


def test_wait_for_mt5_source_times_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(msetup, "find_existing_mt5_source", lambda: None)
    assert msetup.wait_for_mt5_source(timeout_s=0.01, poll_s=0.005) is None


def test_is_busy_error_and_output_tail() -> None:
    assert msetup._is_busy_error("npm ERR! EBUSY: resource busy") is True
    assert msetup._is_busy_error("all good") is False
    tail = msetup._output_tail("\n".join(f"line{i}" for i in range(40)), lines=3)
    assert tail.splitlines() == ["line37", "line38", "line39"]


# ---------- clone progress / cancel ----------


def _clone_fixture(tmp_path: Path):
    src = tmp_path / "src"
    _write(src / msetup.EXE_NAME, "exe")
    targets = [
        msetup.TerminalTarget(
            account_id=f"t{i}",
            folder=tmp_path / f"t{i}",
            exe=tmp_path / f"t{i}" / msetup.EXE_NAME,
        )
        for i in range(3)
    ]
    return src, targets


def test_clone_all_reports_progress(tmp_path: Path) -> None:
    src, targets = _clone_fixture(tmp_path)
    seen: list[tuple[int, int, str]] = []
    msetup.clone_all(
        src,
        targets=targets,
        on_progress=lambda done, total, target: seen.append((done, total, target.account_id)),
    )
    assert seen[0] == (0, 3, "t0")
    assert seen[-1][0] == 3
    assert all(t.exists for t in targets)


def test_clone_all_cancel_stops_before_the_next_terminal(tmp_path: Path) -> None:
    src, targets = _clone_fixture(tmp_path)

    def cancel_after_first(done: int, _total: int, _target) -> bool:
        return done < 1

    with pytest.raises(msetup.SetupError, match="cancelled"):
        msetup.clone_all(src, targets=targets, on_progress=cancel_after_first)
    assert targets[0].exists
    assert not targets[1].exists


# ---------- unattended AutoTrading ----------


def _fake_code_root(tmp_path: Path) -> Path:
    root = tmp_path / "code"
    _write(root / ".venv" / "Scripts" / "python.exe", "py")
    return root


def test_enable_autotrading_reports_each_account(tmp_path: Path, monkeypatch) -> None:
    root = _fake_code_root(tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return type("R", (), {"returncode": 0, "stdout": "AutoTrading ON", "stderr": ""})()

    monkeypatch.setattr(msetup.subprocess, "run", fake_run)
    results = msetup.enable_autotrading(["ic_demo_5", "ic_demo_6"], code_root=root)
    assert [r.ok for r in results] == [True, True]
    assert [r.detail for r in results] == ["AutoTrading ON", "AutoTrading ON"]
    assert calls[0][-1] == "ic_demo_5"
    assert calls[1][-1] == "ic_demo_6"


def test_enable_autotrading_requires_the_venv(tmp_path: Path) -> None:
    with pytest.raises(msetup.SetupError, match="venv python not found"):
        msetup.enable_autotrading(["a"], code_root=tmp_path)


def test_enable_autotrading_timeout_is_reported(tmp_path: Path, monkeypatch) -> None:
    import subprocess as sp

    root = _fake_code_root(tmp_path)

    def fake_run(_cmd, **_kwargs):
        raise sp.TimeoutExpired(cmd="enable_autotrading", timeout=1)

    monkeypatch.setattr(msetup.subprocess, "run", fake_run)
    results = msetup.enable_autotrading(["a"], code_root=root, per_account_timeout_s=1)
    assert results[0].ok is False
    assert "timed out" in results[0].detail
