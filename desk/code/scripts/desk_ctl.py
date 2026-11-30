"""desk — run the platform in the background and keep track of it.

    desk start            start the brain detached (no console window), wait until
                          it answers `system.status`, record it in state/runtime.json
    desk start --ui       ... and launch the cockpit
    desk status           what is running, and is it still the thing we started
    desk stop             graceful `system.shutdown`, terminate only if it hangs
    desk logs [-f]        tail the brain log

Why this exists: normal operation should not need a terminal window that a closed
laptop lid or a stray Ctrl-C can take down. See documentation/RUNBOOK.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

# ruff: noqa: E402 — sys.path shim before package imports
from db.roots import describe_roots, inspect_root  # noqa: E402
from runtime.preflight import reboot_verdict  # noqa: E402
from runtime.state import (  # noqa: E402
    ProcessRecord,
    clear_record,
    pid_alive,
    read_record,
    write_record,
)
from runtime.supervisor import (  # noqa: E402
    SupervisorError,
    spawn_detached,
    start_brain,
    status,
    stop_brain,
    tail_log,
    terminate_pid,
    wait_pid_gone,
)

BRAINS: dict[str, tuple[str, list[str]]] = {
    "desk_run": ("scripts/desk_run.py", []),
    "operator": ("scripts/operator.py", []),
    "soak": ("scripts/acceptance_run.py", ["--live"]),
}
DEFAULT_STATE_DIR = _CODE_ROOT.parent / "state"
DEFAULT_PORT = 7777


def _state_dir(args: argparse.Namespace) -> Path:
    if args.state_dir:
        return Path(args.state_dir)
    env = os.environ.get("DESK_STATE_DIR")
    return Path(env) if env else DEFAULT_STATE_DIR


def _bus_url(host: str, port: int) -> str:
    return f"ws://{host}:{port}"


# ---------- start ----------


def cmd_start(args: argparse.Namespace) -> int:
    state_dir = _state_dir(args)
    entry_rel, extra_argv = BRAINS[args.brain]
    # An explicit --state-dir means "keep everything in one sandbox": DBs included,
    # otherwise the record points at runtime.json while the brain opens the old root.
    db_root = args.db_root
    if db_root is None and args.state_dir is not None:
        db_root = Path(args.state_dir) / "dbs"
    try:
        result = start_brain(
            state_dir=state_dir,
            code_root=_CODE_ROOT,
            entry=_CODE_ROOT / entry_rel,
            extra_argv=extra_argv,
            bus_host=args.host,
            bus_port=args.port,
            ready_timeout_s=args.timeout,
            log_path=state_dir / "logs" / "brain.log",
            db_root=db_root,
        )
    except SupervisorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        for line in tail_log(state_dir / "logs" / "brain.log", 15):
            print(f"  | {line.rstrip()}", file=sys.stderr)
        return 1

    brain = result.record.brain
    assert brain is not None  # start_brain raises when it cannot record
    print(f"brain: pid {brain.pid} on {brain.bus_url} (ready in {result.waited_s:.1f}s)")
    print(f"log:   {brain.log_path}")
    if result.answer:
        winglets = result.answer.get("winglets") or []
        print(f"modules: {len(winglets)} reporting")

    if args.ui:
        return _start_ui(state_dir, args.host, args.port)
    return 0


def _start_ui(state_dir: Path, host: str, port: int) -> int:
    ui_root = _CODE_ROOT / "ui"
    electron = ui_root / "node_modules" / "electron" / "dist" / "electron"
    if sys.platform == "win32":
        electron = electron.with_suffix(".exe")
    main_js = ui_root / "dist-electron" / "electron" / "main.js"
    if not electron.is_file():
        print(
            f"error: Electron not installed ({electron}). Run `npm ci` in {ui_root}.",
            file=sys.stderr,
        )
        return 1
    if not main_js.is_file():
        print(
            f"error: the Electron build is missing ({main_js}). Run `npm run build:bundle`.",
            file=sys.stderr,
        )
        return 1

    env = os.environ.copy()
    env["DESK_BUS_URL"] = _bus_url(host, port)
    env["DESK_UI_MODE"] = "run"
    # Electron is a GUI app: DETACHED_PROCESS gives it no console to inherit, so no
    # stray cmd window appears behind the cockpit.
    flags = 0x00000008 if sys.platform == "win32" else None  # DETACHED_PROCESS
    proc = spawn_detached(
        [str(electron), str(ui_root)],
        cwd=ui_root,
        env=env,
        log_path=state_dir / "logs" / "ui.log",
        creationflags=flags,
    )
    record = read_record(state_dir)
    if record is not None:
        record.ui = ProcessRecord(
            pid=proc.pid,
            started_at=datetime.now(tz=UTC).isoformat(),
            argv=[str(electron), str(ui_root)],
            log_path=str(state_dir / "logs" / "ui.log"),
        )
        write_record(state_dir, record)
    print(f"ui:    pid {proc.pid} ({_bus_url(host, port)})")
    return 0


# ---------- stop ----------


def cmd_stop(args: argparse.Namespace) -> int:
    state_dir = _state_dir(args)
    record = read_record(state_dir)
    code = 0

    ui = record.ui if record is not None else None
    if ui is not None and not args.brain_only and pid_alive(ui.pid):
        if terminate_pid(ui.pid) and wait_pid_gone(ui.pid, 10.0):
            print(f"ui:    stopped (pid {ui.pid})")
            clear_record(state_dir, process="ui")
        else:
            print(f"ui:    pid {ui.pid} did not stop", file=sys.stderr)
            code = 1

    if not args.ui_only:
        result = stop_brain(state_dir=state_dir, graceful_timeout_s=args.timeout)
        if result.path == "not_running":
            print(f"brain: {result.detail}")
        elif result.stopped:
            print(f"brain: stopped ({result.path})")
        else:
            print(f"brain: {result.detail}", file=sys.stderr)
            code = 1
    return code


# ---------- status ----------


def cmd_status(args: argparse.Namespace) -> int:
    state_dir = _state_dir(args)
    result = status(state_dir)
    record = result.record
    ui = record.ui if record is not None else None
    ui_alive = bool(ui and pid_alive(ui.pid))

    if args.json:
        print(
            json.dumps(
                {
                    "running": result.running,
                    "ready": result.ready,
                    "detail": result.detail,
                    "problems": result.problems,
                    "record": result.answer,
                    "pid_alive": result.pid_alive,
                    "port_open": result.port_open,
                    "ui": {"pid": ui.pid if ui else None, "alive": ui_alive},
                    "state_dir": str(state_dir),
                },
                indent=2,
            )
        )
    else:
        print(f"state:    {state_dir}")
        if record is None or record.brain is None:
            print("brain:    not started (no runtime record)")
        else:
            brain = record.brain
            print(f"brain:    pid {brain.pid} · {brain.bus_url} · started {brain.started_at}")
            state = "READY" if result.ready else ("BOOTING" if result.running else "NOT ANSWERING")
            print(f"          {state}")
            if result.answer:
                winglets = result.answer.get("winglets") or []
                online = sum(1 for w in winglets if w.get("state") == "running")
                print(f"modules:  {online}/{len(winglets)} running")
            for problem in result.problems:
                print(f"warning:  {problem}")
            if brain.log_path:
                print(f"log:      {brain.log_path}")
        print(
            f"ui:       {('pid ' + str(ui.pid)) if ui and ui_alive else 'not running'}"
            if record is not None
            else "ui:       not running"
        )
    return 0 if result.running or ui_alive else 3


# ---------- logs ----------


def cmd_logs(args: argparse.Namespace) -> int:
    state_dir = _state_dir(args)
    record = read_record(state_dir)
    path = (
        Path(record.brain.log_path)
        if record is not None and record.brain is not None and record.brain.log_path
        else state_dir / "logs" / "brain.log"
    )
    if args.ui and record is not None and record.ui is not None and record.ui.log_path:
        path = Path(record.ui.log_path)
    if not path.exists():
        print(f"no log yet at {path}", file=sys.stderr)
        return 1

    for line in tail_log(path, args.lines):
        print(line.rstrip())
    if not args.follow:
        return 0

    offset = path.stat().st_size
    try:
        while True:
            time.sleep(0.5)
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            if size < offset:  # rotated
                offset = 0
            if size == offset:
                continue
            with open(path, encoding="utf-8", errors="replace") as handle:
                handle.seek(offset)
                chunk = handle.read()
                offset = handle.tell()
            sys.stdout.write(chunk)
            sys.stdout.flush()
    except KeyboardInterrupt:
        return 0


# ---------- doctor ----------


def cmd_doctor(args: argparse.Namespace) -> int:
    """Report the runtime, the schema versions and every database root it can find."""
    state_dir = _state_dir(args)
    result = status(state_dir)
    record = result.record

    active: Path | None = args.db_root
    if active is None and record is not None and record.brain is not None:
        recorded = record.brain.extra.get("db_root")
        active = Path(recorded) if recorded else None
    if active is None and result.answer and result.answer.get("db_root"):
        active = Path(result.answer["db_root"])

    print(f"state:    {state_dir}")
    print(f"brain:    {'RUNNING' if result.running else 'not running'}  ({result.detail})")
    print(f"active:   {active if active else 'unknown (no runtime record)'}")
    print("roots:")
    roots = describe_roots()
    for info in roots:
        is_active = active is not None and info.path.resolve() == active.resolve()
        marker = "*" if is_active else " "
        print(f" {marker} {info.label:<12} {info.path}")
        print(f"   {'':<12} {info.summary()}")

    problems: list[str] = []
    if active is not None:
        active_info = next(
            (i for i in roots if i.path.resolve() == active.resolve()),
            inspect_root("active", "in use", active),
        )
        stale = [i for i in roots if i.path.resolve() != active.resolve() and i.has_data]
        if stale and not active_info.has_data:
            for info in stale:
                problems.append(
                    f"{active} is empty but {info.path} ({info.label}) has data — "
                    "set DESK_DB_ROOT to the old root to keep using it"
                )
        if not active_info.exists:
            problems.append(f"active root {active} does not exist yet")

    if problems:
        print("warnings:")
        for problem in problems:
            print(f" - {problem}")
    else:
        print("warnings: none")
    return 0


# ---------- preflight ----------


def cmd_preflight_reboot(args: argparse.Namespace) -> int:
    """Decide whether a reboot would lose something (exit 0 = safe, 3 = blocked)."""
    state_dir = _state_dir(args)
    record = read_record(state_dir)
    db_root = args.db_root
    if db_root is None and record is not None and record.brain is not None:
        recorded = record.brain.extra.get("db_root")
        db_root = Path(recorded) if recorded else None
    if db_root is None:
        from db.engines import default_db_root_for

        db_root = default_db_root_for(args.brain if args.brain != "auto" else None)

    verdict = reboot_verdict(
        db_root,
        crisis_lock_path=args.crisis_lock,
        ignore_open_trades=args.ignore_open_trades,
        allow_crisis=args.allow_crisis,
        allow_missing_journals=args.allow_missing_journals,
    )
    if args.json:
        print(json.dumps(verdict.to_dict(), indent=2))
    else:
        print(f"db root:  {verdict.facts['db_root']}")
        open_trades = verdict.facts["open_trades"]
        pending_orders = verdict.facts["pending_orders"]
        print(
            "journal:  "
            f"{'unknown' if open_trades is None else open_trades} open trade(s), "
            f"{'unknown' if pending_orders is None else pending_orders} resting order(s), "
            f"crisis lock {'yes' if verdict.facts['crisis_active'] else 'no'}"
        )
        if verdict.safe:
            print("verdict:  SAFE to stop the platform and reboot")
        else:
            print("verdict:  DO NOT REBOOT")
            for reason in verdict.reasons:
                print(f"  - {reason}")
    return 0 if verdict.safe else 3


# ---------- parser ----------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desk", description="Start, stop and inspect the desk platform."
    )
    parser.add_argument("--state-dir", type=Path, default=None, help="default: desk/state")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="start the brain detached")
    start.add_argument("--brain", choices=sorted(BRAINS), default="desk_run")
    start.add_argument("--host", default="127.0.0.1")
    start.add_argument("--port", type=int, default=DEFAULT_PORT)
    start.add_argument("--timeout", type=float, default=90.0, help="readiness timeout (s)")
    start.add_argument("--ui", action="store_true", help="also launch the cockpit")
    start.add_argument("--db-root", type=Path, default=None, help="override the brain's DB folder")
    start.set_defaults(func=cmd_start)

    stop = sub.add_parser("stop", help="stop the brain (and the cockpit)")
    stop.add_argument("--timeout", type=float, default=20.0, help="graceful timeout (s)")
    stop.add_argument("--brain-only", action="store_true")
    stop.add_argument("--ui-only", action="store_true")
    stop.set_defaults(func=cmd_stop)

    stat = sub.add_parser("status", help="what is running")
    stat.add_argument("--json", action="store_true")
    stat.set_defaults(func=cmd_status)

    doc = sub.add_parser("doctor", help="runtime + schema versions + every database root on disk")
    doc.add_argument("--db-root", type=Path, default=None, help="override the active root")
    doc.set_defaults(func=cmd_doctor)

    logs = sub.add_parser("logs", help="tail the brain log")
    logs.add_argument("-f", "--follow", action="store_true")
    logs.add_argument("-n", "--lines", type=int, default=40)
    logs.add_argument("--ui", action="store_true", help="tail the cockpit log instead")
    logs.set_defaults(func=cmd_logs)

    pre = sub.add_parser(
        "preflight-reboot",
        help="is it safe to stop everything and reboot? (exit 0 = yes, 3 = no)",
    )
    pre.add_argument("--json", action="store_true")
    pre.add_argument("--db-root", type=Path, default=None)
    pre.add_argument(
        "--brain",
        choices=["auto", *sorted(BRAINS)],
        default="auto",
        help="which brain's DB root to inspect when nothing is recorded",
    )
    pre.add_argument("--crisis-lock", type=Path, default=None)
    pre.add_argument(
        "--ignore-open-trades",
        type=int,
        default=0,
        help="tolerate up to N open PAPER trades (never use for demo/live)",
    )
    pre.add_argument("--allow-crisis", action="store_true")
    pre.add_argument(
        "--allow-missing-journals",
        action="store_true",
        help="treat a missing journals DB as 'never traded' instead of blocking",
    )
    pre.set_defaults(func=cmd_preflight_reboot)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
