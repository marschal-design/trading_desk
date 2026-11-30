"""Tests for the MT5 startup-config generator (MUSTDO #8 / Phase 9)."""

from __future__ import annotations

from pathlib import Path

from modules.terminal_manager.startup_config import StartupConfig, write_startup_config


class TestToIniText:
    def test_default_enables_experts(self) -> None:
        txt = StartupConfig().to_ini_text()
        assert "[Common]" in txt
        assert "ExpertsEnable=1" in txt  # AutoTrading on — the whole point
        assert "ExpertsDllImport=0" in txt  # DLL imports stay off
        # no creds when not provided
        assert "Login=" not in txt
        assert "Password=" not in txt

    def test_disable_experts(self) -> None:
        assert "ExpertsEnable=0" in StartupConfig(experts_enable=False).to_ini_text()

    def test_with_login_includes_session(self) -> None:
        txt = StartupConfig(login=52861947, password="secret", server="srv").to_ini_text()
        assert "Login=52861947" in txt
        assert "Password=secret" in txt
        assert "Server=srv" in txt

    def test_crlf_line_endings(self) -> None:
        # MT5 ini convention is CRLF
        assert "\r\n" in StartupConfig().to_ini_text()


class TestWriteStartupConfig:
    def test_writes_utf16_with_bom(self, tmp_path: Path) -> None:
        p = write_startup_config(tmp_path / "start.ini", StartupConfig())
        raw = p.read_bytes()
        # UTF-16LE BOM
        assert raw[:2] == b"\xff\xfe"
        # decodes back + contains the key
        assert "ExpertsEnable=1" in raw.decode("utf-16")

    def test_creates_parent_dir(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "deeper" / "start.ini"
        p = write_startup_config(target, StartupConfig())
        assert p.is_file()

    def test_overwrites_existing(self, tmp_path: Path) -> None:
        target = tmp_path / "start.ini"
        write_startup_config(target, StartupConfig(experts_enable=False))
        write_startup_config(target, StartupConfig(experts_enable=True))
        assert "ExpertsEnable=1" in target.read_text(encoding="utf-16")


class TestSpawnerWiring:
    def test_spawn_passes_config_arg(self, tmp_path: Path, monkeypatch) -> None:
        """spawn_mt5(startup_config_path=...) must add /config:<path> to argv."""
        import subprocess

        from modules.terminal_manager import spawner

        captured: dict = {}

        class _FakePopen:
            def __init__(self, argv, **kw):  # noqa: ANN001
                captured["argv"] = argv
                self.pid = 4321

            def poll(self):
                return None

        # make the exe path "exist"
        exe = tmp_path / "terminal64.exe"
        exe.write_text("x")
        cfg_path = tmp_path / "start.ini"

        monkeypatch.setattr(subprocess, "Popen", _FakePopen)
        # short-circuit fork discovery to just return the parent pid
        monkeypatch.setattr(spawner, "_discover_post_fork_pid", lambda **kw: 4321)

        from modules.terminal_manager.spawner import TerminalConfig, spawn_mt5

        spawn_mt5(
            TerminalConfig(account_id="t", exe_path=exe),
            fork_wait_s=0.0,
            startup_config_path=cfg_path,
        )

        assert f"/config:{cfg_path}" in captured["argv"]
        assert "/portable" in captured["argv"]

    def test_spawn_without_config_has_no_config_arg(self, tmp_path: Path, monkeypatch) -> None:
        import subprocess

        from modules.terminal_manager import spawner

        captured: dict = {}

        class _FakePopen:
            def __init__(self, argv, **kw):  # noqa: ANN001
                captured["argv"] = argv
                self.pid = 4321

            def poll(self):
                return None

        exe = tmp_path / "terminal64.exe"
        exe.write_text("x")
        monkeypatch.setattr(subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(spawner, "_discover_post_fork_pid", lambda **kw: 4321)

        from modules.terminal_manager.spawner import TerminalConfig, spawn_mt5

        spawn_mt5(TerminalConfig(account_id="t", exe_path=exe), fork_wait_s=0.0)
        assert not any("/config:" in a for a in captured["argv"])
