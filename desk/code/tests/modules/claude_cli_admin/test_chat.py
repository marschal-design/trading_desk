"""UserChatGateway tests with mocked ClaudeCliRunner."""

from __future__ import annotations

from unittest.mock import MagicMock

from modules.claude_cli_admin import ClaudeCliResult, UserChatGateway


def _mock_runner(stdout: str = "ok", returncode: int = 0) -> MagicMock:
    runner = MagicMock()
    runner.run_prompt.return_value = ClaudeCliResult(
        prompt_chars=42,
        stdout=stdout,
        stderr="",
        returncode=returncode,
        duration_s=0.15,
    )
    return runner


class TestAsk:
    def test_basic_ask_returns_turn(self) -> None:
        runner = _mock_runner(stdout="Hello back.")
        gw = UserChatGateway(runner)
        turn = gw.ask("hi there")
        assert turn.response == "Hello back."
        assert turn.response_chars == len("Hello back.")
        assert turn.user_message_chars == len("hi there")
        assert turn.context_block_count == 0
        assert turn.returncode == 0
        assert turn.error is None

    def test_context_blocks_included_in_prompt(self) -> None:
        runner = _mock_runner()
        gw = UserChatGateway(runner)
        gw.ask(
            "What changed?",
            context_blocks=["recent findings: 3 open", "active strats: 2"],
        )
        called_prompt = runner.run_prompt.call_args[0][0]
        assert "[Context]" in called_prompt
        assert "recent findings: 3 open" in called_prompt
        assert "active strats: 2" in called_prompt
        assert "[User question]" in called_prompt
        assert "What changed?" in called_prompt

    def test_no_context_uses_raw_user_message(self) -> None:
        runner = _mock_runner()
        gw = UserChatGateway(runner)
        gw.ask("plain prompt")
        called_prompt = runner.run_prompt.call_args[0][0]
        assert called_prompt == "plain prompt"

    def test_nonzero_returncode_recorded_with_stderr(self) -> None:
        runner = MagicMock()
        runner.run_prompt.return_value = ClaudeCliResult(
            prompt_chars=10,
            stdout="",
            stderr="rate limited",
            returncode=2,
            duration_s=0.05,
        )
        gw = UserChatGateway(runner)
        turn = gw.ask("hi")
        assert turn.returncode == 2
        assert turn.error == "rate limited"

    def test_timeout_passed_through(self) -> None:
        runner = _mock_runner()
        gw = UserChatGateway(runner)
        gw.ask("hi", timeout_s=5.0)
        kwargs = runner.run_prompt.call_args.kwargs
        assert kwargs["timeout_s"] == 5.0
