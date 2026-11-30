"""The launcher must hand the boot's gate secret to the execution subprocess.

Without it the child cannot verify gate tickets and refuses to start (audit C3), so a
regression here would look like "execution processes never come up".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from modules.broker_bridge.launchers import SubprocessExecutionLauncher


class _FakePopen:
    pid = 4242

    def __init__(self, cmd, **kwargs) -> None:
        self.cmd = cmd
        self.kwargs = kwargs


def test_launch_passes_the_gate_secret(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    def _fake_popen(cmd, **kwargs):  # noqa: ANN001, ANN202
        proc = _FakePopen(cmd, **kwargs)
        captured.update(cmd=cmd, kwargs=kwargs)
        return proc

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    launcher = SubprocessExecutionLauncher(
        bus_url="ws://127.0.0.1:7777",
        code_root=tmp_path,
        log_dir=tmp_path / "logs",
        gate_secret="boot-secret",
    )
    launcher.launch("ic_demo_5")

    assert captured["kwargs"]["env"]["DESK_GATE_SECRET"] == "boot-secret"
    # The rest of the environment is inherited, not replaced.
    assert len(captured["kwargs"]["env"]) > 1


def test_launch_without_a_secret_does_not_inject_one(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    def _fake_popen(cmd, **kwargs):  # noqa: ANN001, ANN202
        captured.update(kwargs=kwargs)
        return _FakePopen(cmd, **kwargs)

    monkeypatch.delenv("DESK_GATE_SECRET", raising=False)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    launcher = SubprocessExecutionLauncher(
        bus_url="ws://127.0.0.1:7777", code_root=tmp_path, log_dir=tmp_path / "logs"
    )
    launcher.launch("ic_demo_5")

    assert "DESK_GATE_SECRET" not in captured["kwargs"]["env"]
