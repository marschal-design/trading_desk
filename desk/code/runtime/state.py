"""`state/runtime.json` — what the supervisor started, and how to find it again.

"Something is listening on the port" is not an answer: it may be a leftover brain
from a previous run, another app, or a half-booted process. The record carries the
pid, boot time and log path, and `system.status` on the bus confirms it is *ours*.
Both together are the source of truth.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
STILL_ACTIVE = 259


@dataclass
class ProcessRecord:
    """One supervised process (brain or UI)."""

    pid: int
    started_at: str
    argv: list[str] = field(default_factory=list)
    log_path: str | None = None
    bus_url: str | None = None
    port: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class RuntimeRecord:
    brain: ProcessRecord | None = None
    ui: ProcessRecord | None = None
    version: str = ""
    state_dir: str = ""
    schema: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "version": self.version,
            "state_dir": self.state_dir,
            "brain": asdict(self.brain) if self.brain else None,
            "ui": asdict(self.ui) if self.ui else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RuntimeRecord:
        def _proc(section: Any) -> ProcessRecord | None:
            if not isinstance(section, dict) or section.get("pid") is None:
                return None
            return ProcessRecord(
                pid=int(section["pid"]),
                started_at=str(section.get("started_at") or ""),
                argv=list(section.get("argv") or []),
                log_path=section.get("log_path"),
                bus_url=section.get("bus_url"),
                port=section.get("port"),
                extra=dict(section.get("extra") or {}),
            )

        return cls(
            brain=_proc(raw.get("brain")),
            ui=_proc(raw.get("ui")),
            version=str(raw.get("version") or ""),
            state_dir=str(raw.get("state_dir") or ""),
            schema=int(raw.get("schema") or SCHEMA_VERSION),
        )


def runtime_file(state_dir: Path | str) -> Path:
    return Path(state_dir) / "runtime.json"


def read_record(state_dir: Path | str) -> RuntimeRecord | None:
    """Read the record; a missing or corrupt file is simply "nothing running"."""
    path = runtime_file(state_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return RuntimeRecord.from_dict(raw)


def write_record(state_dir: Path | str, record: RuntimeRecord) -> Path:
    """Atomic write: a crash mid-write must never leave a half-valid record."""
    path = runtime_file(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def clear_record(state_dir: Path | str, *, process: str | None = None) -> None:
    """Drop the record (or one section of it) without touching the other."""
    path = runtime_file(state_dir)
    if process is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    record = read_record(state_dir)
    if record is None:
        return
    setattr(record, process, None)
    if record.brain is None and record.ui is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    write_record(state_dir, record)


def pid_alive(pid: int) -> bool:
    """True iff `pid` is a live process.

    Windows has no signal 0: `os.kill(pid, 0)` would terminate the process, so ask
    the kernel for the exit code instead. ANY process on POSIX could be reaped into
    a different one reusing the pid; the bus `system.status` answer is what pins
    identity, this only answers "is anything there".
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
