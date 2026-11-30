"""Subprocess wrapper around the `claude` CLI binary.

Uses `claude -p "<prompt>"` (one-shot non-interactive) by default. Captures
stdout + stderr + exit code + duration. Per doctrine §12.1: zero
credential management; user runs `claude /login` once outside platform.

Health check on startup: `check_claude_cli_available()` runs `claude --version`
with timeout. If it fails the host winglet should refuse to start the
audit cron + chat gateway and emit a CRITICAL finding instead.
"""

from __future__ import annotations

import logging
import shutil
import subprocess  # noqa: S404 — controlled invocation of `claude` CLI binary
from dataclasses import dataclass
from time import perf_counter

from errors.taxonomy import PersistentError

_log = logging.getLogger(__name__)

DEFAULT_CLI_TIMEOUT_S = 60.0
DEFAULT_HEALTHCHECK_TIMEOUT_S = 10.0


class ClaudeCliError(PersistentError):
    """`claude` CLI binary missing, non-zero exit, or timeout."""


@dataclass(frozen=True)
class ClaudeCliResult:
    """Result of one `claude -p` invocation."""

    prompt_chars: int
    stdout: str
    stderr: str
    returncode: int
    duration_s: float


def check_claude_cli_available(
    *,
    binary: str = "claude",
    timeout_s: float = DEFAULT_HEALTHCHECK_TIMEOUT_S,
) -> str:
    """Confirm the `claude` CLI is on PATH + responds to `--version`.

    Returns the version string on success; raises ClaudeCliError on
    missing binary / non-zero exit / timeout.
    """
    resolved = shutil.which(binary)
    if resolved is None:
        raise ClaudeCliError(
            f"`{binary}` CLI not found on PATH",
            context={"binary": binary},
        )
    try:
        proc = subprocess.run(  # noqa: S603 — binary resolved via shutil.which
            [resolved, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise ClaudeCliError(
            f"`{binary} --version` timed out after {timeout_s}s",
            context={"binary": binary, "timeout_s": timeout_s},
        ) from e
    if proc.returncode != 0:
        raise ClaudeCliError(
            f"`{binary} --version` exit {proc.returncode}",
            context={
                "binary": binary,
                "returncode": proc.returncode,
                "stderr": proc.stderr[:512],
            },
        )
    return proc.stdout.strip()


class ClaudeCliRunner:
    """Run `claude -p "<prompt>"` and capture output.

    Intentionally minimal: no conversation memory (each call is one-shot),
    no streaming, no tool use. Phase 5 MVP scope. Tier-L (read-only).
    """

    def __init__(
        self,
        *,
        binary: str = "claude",
        default_timeout_s: float = DEFAULT_CLI_TIMEOUT_S,
    ) -> None:
        resolved = shutil.which(binary)
        if resolved is None:
            raise ClaudeCliError(
                f"`{binary}` CLI not found on PATH",
                context={"binary": binary},
            )
        self.binary = resolved
        self.default_timeout_s = default_timeout_s

    def run_prompt(
        self,
        prompt: str,
        *,
        timeout_s: float | None = None,
        extra_args: list[str] | None = None,
    ) -> ClaudeCliResult:
        """One-shot `claude -p "<prompt>"`. Returns capture; raises only
        on missing binary, timeout, or subprocess explosion. Non-zero
        exit codes are RETURNED so callers can inspect stderr.
        """
        timeout = timeout_s if timeout_s is not None else self.default_timeout_s
        argv: list[str] = [self.binary, "-p", prompt]
        if extra_args:
            argv.extend(extra_args)

        started = perf_counter()
        try:
            proc = subprocess.run(  # noqa: S603 — binary resolved + args list, no shell
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            raise ClaudeCliError(
                f"`{self.binary} -p` timed out after {timeout}s",
                context={
                    "binary": self.binary,
                    "timeout_s": timeout,
                    "prompt_chars": len(prompt),
                },
            ) from e
        duration = perf_counter() - started

        return ClaudeCliResult(
            prompt_chars=len(prompt),
            stdout=proc.stdout,
            stderr=proc.stderr,
            returncode=proc.returncode,
            duration_s=duration,
        )
