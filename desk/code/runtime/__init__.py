"""Runtime supervisor — start/stop/inspect the brain without an open terminal."""

from .preflight import RebootVerdict, reboot_verdict
from .state import (
    ProcessRecord,
    RuntimeRecord,
    clear_record,
    pid_alive,
    read_record,
    runtime_file,
    write_record,
)
from .supervisor import (
    StartResult,
    StatusResult,
    StopResult,
    SupervisorError,
    bus_call,
    bus_status,
    spawn_detached,
    start_brain,
    status,
    stop_brain,
    tail_log,
    terminate_pid,
    wait_for_bus,
    wait_pid_gone,
)

__all__ = [
    "ProcessRecord",
    "RebootVerdict",
    "RuntimeRecord",
    "StartResult",
    "StatusResult",
    "StopResult",
    "SupervisorError",
    "bus_call",
    "bus_status",
    "clear_record",
    "pid_alive",
    "read_record",
    "reboot_verdict",
    "runtime_file",
    "spawn_detached",
    "start_brain",
    "status",
    "stop_brain",
    "tail_log",
    "terminate_pid",
    "wait_for_bus",
    "wait_pid_gone",
    "write_record",
]
