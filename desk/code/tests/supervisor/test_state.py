"""runtime.json is the supervisor's memory; it must survive corruption and partial clears."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from runtime.state import (
    ProcessRecord,
    RuntimeRecord,
    clear_record,
    pid_alive,
    read_record,
    runtime_file,
    write_record,
)

_PID = 1234


def _record(pid: int = _PID) -> RuntimeRecord:
    return RuntimeRecord(
        brain=ProcessRecord(
            pid=pid,
            started_at="2026-11-23T10:00:00+00:00",
            argv=["python", "desk_run.py"],
            log_path="C:/tmp/brain.log",
            bus_url="ws://127.0.0.1:7777",
            port=7777,
        ),
        version="0.1.0",
        state_dir="C:/tmp/state",
    )


def test_round_trip(tmp_path: Path) -> None:
    write_record(tmp_path, _record())

    record = read_record(tmp_path)

    assert record is not None
    assert record.brain is not None
    assert record.brain.pid == _PID
    assert record.brain.bus_url == "ws://127.0.0.1:7777"
    assert record.version == "0.1.0"
    assert not runtime_file(tmp_path).with_suffix(".json.tmp").exists()


def test_missing_or_corrupt_record_reads_as_nothing_running(tmp_path: Path) -> None:
    assert read_record(tmp_path) is None
    runtime_file(tmp_path).write_text("{not json", encoding="utf-8")
    assert read_record(tmp_path) is None
    runtime_file(tmp_path).write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert read_record(tmp_path) is None


def test_clearing_one_process_keeps_the_other(tmp_path: Path) -> None:
    record = _record()
    record.ui = ProcessRecord(pid=99, started_at="2026-11-23T10:05:00+00:00")
    write_record(tmp_path, record)

    clear_record(tmp_path, process="ui")

    remaining = read_record(tmp_path)
    assert remaining is not None
    assert remaining.ui is None
    assert remaining.brain is not None

    clear_record(tmp_path, process="brain")
    assert read_record(tmp_path) is None


def test_pid_alive_says_yes_for_this_process_and_no_for_a_reaped_child() -> None:
    assert pid_alive(0) is False
    assert pid_alive(-1) is False
    assert pid_alive(os.getpid()) is True

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    assert pid_alive(child.pid) is False
