"""The supervisor's state machine, driven against a real child process.

No brain is started: `start_brain` is called with an injected readiness probe and a
stand-in entry script that just sleeps, so this tests spawn/record/stop without a
bus or a database. The port used is deliberately closed, which is what exercises the
terminate fallback.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from runtime.state import ProcessRecord, RuntimeRecord, pid_alive, read_record, write_record
from runtime.supervisor import (
    SupervisorError,
    is_boot_complete,
    spawn_detached,
    start_brain,
    status,
    stop_brain,
    tail_log,
    wait_for_bus,
)

CLOSED_PORT = 29555


@pytest.fixture
def sleeper(tmp_path: Path) -> Path:
    entry = tmp_path / "sleeper.py"
    entry.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    return entry


def test_status_without_a_record_says_not_started(tmp_path: Path) -> None:
    result = status(tmp_path)
    assert result.running is False
    assert "no runtime record" in result.detail


def test_status_reports_a_stale_record(tmp_path: Path) -> None:
    child = spawn_detached([sys.executable, "-c", "pass"], cwd=tmp_path)
    child.wait(timeout=30)
    write_record(
        tmp_path,
        RuntimeRecord(
            brain=ProcessRecord(pid=child.pid, started_at="2026-11-23T10:00:00+00:00"),
            state_dir=str(tmp_path),
        ),
    )

    result = status(tmp_path)

    assert result.running is False
    assert result.pid_alive is False
    assert any("not running" in problem for problem in result.problems)


def test_start_records_the_pid_and_stop_terminates_when_the_bus_is_silent(
    tmp_path: Path, sleeper: Path
) -> None:
    result = start_brain(
        state_dir=tmp_path,
        code_root=tmp_path,
        entry=sleeper,
        bus_port=CLOSED_PORT,
        ready_timeout_s=5.0,
        log_path=tmp_path / "logs" / "brain.log",
        # No pid in the answer: the supervisor must fall back to the pid it spawned.
        probe=lambda: {"winglets": [{"name": "logging-module", "state": "running"}]},
    )

    brain = result.record.brain
    assert brain is not None
    assert result.ready is True
    assert pid_alive(brain.pid)
    recorded = read_record(tmp_path)
    assert recorded is not None and recorded.brain is not None
    assert recorded.brain.pid == brain.pid
    assert (tmp_path / "logs" / "brain.log").exists()

    stopped = stop_brain(state_dir=tmp_path, graceful_timeout_s=1.0, kill_timeout_s=10.0)

    assert stopped.stopped is True
    assert stopped.path == "terminated"
    assert pid_alive(brain.pid) is False
    assert read_record(tmp_path) is None


def test_start_refuses_to_double_start(tmp_path: Path, sleeper: Path) -> None:
    start_brain(
        state_dir=tmp_path,
        code_root=tmp_path,
        entry=sleeper,
        bus_port=CLOSED_PORT,
        ready_timeout_s=5.0,
        probe=lambda: {"winglets": []},
    )
    try:
        with pytest.raises(SupervisorError, match="already running"):
            start_brain(
                state_dir=tmp_path,
                code_root=tmp_path,
                entry=sleeper,
                bus_port=CLOSED_PORT,
                ready_timeout_s=5.0,
                probe=lambda: {"winglets": []},
            )
    finally:
        stop_brain(state_dir=tmp_path, graceful_timeout_s=0.5)


def test_start_fails_and_cleans_up_when_the_brain_never_answers(
    tmp_path: Path, sleeper: Path
) -> None:
    with pytest.raises(SupervisorError, match="did not become ready"):
        start_brain(
            state_dir=tmp_path,
            code_root=tmp_path,
            entry=sleeper,
            bus_port=CLOSED_PORT,
            ready_timeout_s=0.5,
            probe=lambda: None,
        )
    # No record written; the orphan we started is gone too.
    assert read_record(tmp_path) is None


def test_a_brain_that_answers_but_is_still_booting_is_not_ready() -> None:
    """Answering `system.status` is not readiness: boot_complete is."""
    answers = [{"pid": 1, "boot_complete": False}] * 3 + [{"pid": 1, "boot_complete": True}]
    seen: list[dict] = []

    def probe() -> dict:
        answer = answers[min(len(seen), len(answers) - 1)]
        seen.append(answer)
        return answer

    answer, _ = wait_for_bus(
        "ws://127.0.0.1:1", timeout_s=2.0, interval_s=0.01, probe=probe, ready_only=True
    )

    assert answer is not None and answer["boot_complete"] is True
    assert len(seen) == 4, "it must keep polling while boot_complete is false"


def test_a_brain_that_never_finishes_booting_times_out() -> None:
    answer, _ = wait_for_bus(
        "ws://127.0.0.1:1",
        timeout_s=0.05,
        interval_s=0.01,
        probe=lambda: {"pid": 1, "boot_complete": False},
        ready_only=True,
    )
    assert answer is None


def test_boot_complete_missing_means_an_older_brain_and_counts_as_ready() -> None:
    assert is_boot_complete({"pid": 1}) is True
    assert is_boot_complete({"pid": 1, "boot_complete": False}) is False
    assert is_boot_complete(None) is False


def test_stop_with_a_dead_pid_reports_nothing_to_do(tmp_path: Path) -> None:
    child = spawn_detached([sys.executable, "-c", "pass"], cwd=tmp_path)
    child.wait(timeout=30)
    write_record(
        tmp_path,
        RuntimeRecord(brain=ProcessRecord(pid=child.pid, started_at="x")),
    )

    result = stop_brain(state_dir=tmp_path, graceful_timeout_s=0.5)

    assert result.stopped is True
    assert result.path == "not_running"
    assert read_record(tmp_path) is None


def test_tail_log_returns_the_last_lines_and_tolerates_a_missing_file(tmp_path: Path) -> None:
    assert tail_log(tmp_path / "nope.log") == []
    log = tmp_path / "brain.log"
    log.write_text("\n".join(f"line {i}" for i in range(10)) + "\n", encoding="utf-8")
    assert [line.strip() for line in tail_log(log, 3)] == ["line 7", "line 8", "line 9"]
