"""ClaudeCliRunner + health check tests with mocked subprocess."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from modules.claude_cli_admin import (
    ClaudeCliError,
    ClaudeCliRunner,
    check_claude_cli_available,
)

# ---------- check_claude_cli_available ----------


class TestHealthCheck:
    def test_missing_binary_raises(self) -> None:
        with (
            patch("modules.claude_cli_admin.cli.shutil.which", return_value=None),
            pytest.raises(ClaudeCliError, match="not found on PATH"),
        ):
            check_claude_cli_available(binary="claude")

    def test_version_success_returns_version(self) -> None:
        with (
            patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"),
            patch("modules.claude_cli_admin.cli.subprocess.run") as run,
        ):
            run.return_value = MagicMock(returncode=0, stdout="claude 1.2.3\n", stderr="")
            v = check_claude_cli_available(binary="claude")
            assert v == "claude 1.2.3"

    def test_nonzero_exit_raises(self) -> None:
        with (
            patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"),
            patch("modules.claude_cli_admin.cli.subprocess.run") as run,
        ):
            run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
            with pytest.raises(ClaudeCliError, match="exit 1"):
                check_claude_cli_available(binary="claude")

    def test_timeout_raises(self) -> None:
        with (
            patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"),
            patch("modules.claude_cli_admin.cli.subprocess.run") as run,
        ):
            run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=5)
            with pytest.raises(ClaudeCliError, match="timed out"):
                check_claude_cli_available(binary="claude", timeout_s=5)


# ---------- ClaudeCliRunner ----------


class TestRunner:
    def test_init_raises_when_binary_missing(self) -> None:
        with (
            patch("modules.claude_cli_admin.cli.shutil.which", return_value=None),
            pytest.raises(ClaudeCliError, match="not found"),
        ):
            ClaudeCliRunner(binary="claude")

    def test_run_prompt_returns_capture(self) -> None:
        with patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"):
            runner = ClaudeCliRunner(binary="claude")
        with patch("modules.claude_cli_admin.cli.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="hello world\n", stderr="")
            result = runner.run_prompt("hi")
            assert result.returncode == 0
            assert result.stdout == "hello world\n"
            assert result.prompt_chars == 2
            # argv should include -p flag
            args = run.call_args[0][0]
            assert "-p" in args
            assert "hi" in args

    def test_run_prompt_returns_nonzero_exit(self) -> None:
        """Non-zero exit does NOT raise — caller inspects stderr."""
        with patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"):
            runner = ClaudeCliRunner(binary="claude")
        with patch("modules.claude_cli_admin.cli.subprocess.run") as run:
            run.return_value = MagicMock(returncode=2, stdout="", stderr="rate limited")
            result = runner.run_prompt("hi")
            assert result.returncode == 2
            assert result.stderr == "rate limited"

    def test_timeout_raises(self) -> None:
        with patch("modules.claude_cli_admin.cli.shutil.which", return_value="/usr/bin/claude"):
            runner = ClaudeCliRunner(binary="claude")
        with patch("modules.claude_cli_admin.cli.subprocess.run") as run:
            run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=5)
            with pytest.raises(ClaudeCliError, match="timed out"):
                runner.run_prompt("hi", timeout_s=5)
