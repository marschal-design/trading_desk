"""desk-cli — operational control surface for the platform (Phase 9.F).

One entry point with subcommands, in the style of scripts/register_template.py. These
are the controls "the big autonomous work" needs: declare accounts, deploy instances,
inspect, and reconcile a manifest into reality.

  desk-cli add-account   --account-id ic_demo_5 --broker ic_markets --account-type demo
                         [--login N --server S --mt5-path P --daily-dd-budget-pct 5.0]
  desk-cli list          [accounts|strategies|instances|all]
  desk-cli spawn         --strategy v2-btc-simpel --account ic_demo_5 --run-tag v10
                         [--override key=value ...]
  desk-cli despawn       --instance <instance_id>
  desk-cli reconcile     --manifest desk/deployment/manifest.json [--dry-run]

All commands act on one platform.db. Which one is resolved, never guessed silently:
`--db` · `DESK_DB_ROOT` · the running brain's own reported root · a root that holds
the data · the paper-pilot default (`desk/code/desk-data`). The chosen path is printed
with the reason, and a read never creates a database in the wrong place. They do NOT
touch a running bus — spawn/despawn here prepare DB rows + instance folders; a running
orchestrator picks them up via its own spawn flow / boot reconcile. (Live registration
through the bus stays the orchestrator's job.)

add-account closes MUSTDO #9 (was: hand-written SQLAlchemy snippet).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402 — sys.path shim before package imports
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.base import PlatformBase
from db.engines import run_db_root
from db.models import Account, Instance, Strategy
from db.roots import describe_roots

REPO_ROOT = _CODE_ROOT.parent.parent
DEFAULT_MANIFEST = REPO_ROOT / "desk" / "deployment" / "manifest.json"
_VALID_ACCOUNT_TYPES = ("paper", "demo", "live")


def _engine(db_path: Path, *, create: bool = True) -> Engine:
    """Open platform.db, creating it only when the command actually writes.

    A read (`list`) must never create a database: an empty file in the wrong root
    looks like a freshly installed platform and then shows up in `doctor` as a
    third root nobody meant to have.
    """
    if not create and not db_path.exists():
        raise FileNotFoundError(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{db_path.resolve()}", future=True)
    PlatformBase.metadata.create_all(engine)  # idempotent; safe for fresh/dev DBs
    return engine


# ---------- which platform.db? ----------


def resolve_db(explicit: Path | None) -> tuple[Path, str]:
    """The platform.db to act on, and why — never a silently empty one.

    Order: `--db` · `DESK_DB_ROOT` · the running brain's own reported root · a root
    that holds the data · the paper-pilot default. The brain is the authority when
    it is up, because that is the database the platform is actually using.
    """
    if explicit is not None:
        return explicit, "explicit --db"
    env = os.environ.get("DESK_DB_ROOT")
    if env:
        return Path(env).expanduser() / "platform.db", "DESK_DB_ROOT"

    running = _db_root_of_running_brain()
    if running is not None:
        return running / "platform.db", "running brain"

    default = run_db_root() / "platform.db"
    if not default.exists():
        with_data = [
            info
            for info in describe_roots()
            if (info.path / "platform.db").exists() and info.has_data
        ]
        if len(with_data) == 1:
            return with_data[0].path / "platform.db", f"data found in {with_data[0].path}"
    return default, "paper-pilot default"


def _db_root_of_running_brain() -> Path | None:
    """`system.status.db_root` of a brain answering on the configured port."""
    from runtime.supervisor import bus_status

    port = os.environ.get("DESK_BUS_PORT", "7777")
    answer = bus_status(f"ws://127.0.0.1:{port}", timeout_s=1.0)
    root = (answer or {}).get("db_root")
    return Path(root) if isinstance(root, str) and root else None


def _missing_db_hint(db_path: Path) -> str:
    others = [info for info in describe_roots() if info.path.resolve() != db_path.parent.resolve()]
    lines = [f"no platform.db at {db_path}"]
    with_data = [info for info in others if (info.path / "platform.db").exists() and info.has_data]
    for info in with_data[:3]:
        lines.append(
            f"  found data in {info.path} ({info.label}): {info.summary()}\n"
            f"  → desk-cli --db {info.path / 'platform.db'} list"
        )
    if not with_data:
        lines.append("  no other database root has platform data; start the brain first")
    return "\n".join(lines)


# ---------- add-account (MUSTDO #9) ----------


def cmd_add_account(args: argparse.Namespace) -> int:
    if args.account_type not in _VALID_ACCOUNT_TYPES:
        print(f"ERROR: --account-type must be one of {_VALID_ACCOUNT_TYPES}", file=sys.stderr)
        return 2
    engine = _engine(args.db)
    with Session(engine) as s:
        if s.get(Account, args.account_id) is not None:
            print(f"ERROR: account '{args.account_id}' already exists", file=sys.stderr)
            return 1
        s.add(
            Account(
                account_id=args.account_id,
                broker=args.broker,
                account_type=args.account_type,
                login=args.login,
                server=args.server,
                mt5_path=args.mt5_path,
                status="active",
                daily_dd_budget_pct=args.daily_dd_budget_pct,
            )
        )
        s.commit()
    print(f"[OK] account '{args.account_id}' added ({args.broker}/{args.account_type})")
    return 0


# ---------- list ----------


def cmd_list(args: argparse.Namespace) -> int:
    try:
        engine = _engine(args.db, create=False)
    except FileNotFoundError:
        print(_missing_db_hint(args.db), file=sys.stderr)
        return 1
    what = args.what
    with Session(engine) as s:
        if what in ("accounts", "all"):
            rows = s.execute(select(Account)).scalars().all()
            print(f"\nAccounts ({len(rows)}):")
            for a in rows:
                print(
                    f"  {a.account_id:<18} {a.broker:<12} {a.account_type:<6} "
                    f"dd={a.daily_dd_budget_pct}% status={a.status}"
                )
        if what in ("strategies", "all"):
            rows = s.execute(select(Strategy)).scalars().all()
            print(f"\nStrategies ({len(rows)}):")
            for st in rows:
                print(
                    f"  {st.strategy_id:<22} magic_base={st.magic_base} "
                    f"v{st.template_version} status={st.status} enabled={st.enabled}"
                )
        if what in ("instances", "all"):
            rows = s.execute(select(Instance)).scalars().all()
            print(f"\nInstances ({len(rows)}):")
            for i in rows:
                print(f"  {i.instance_id:<40} magic={i.magic} status={i.status}")
    print()
    return 0


# ---------- spawn / despawn ----------


def _parse_overrides(pairs: list[str] | None) -> dict:
    out: dict = {}
    for p in pairs or []:
        if "=" not in p:
            raise ValueError(f"--override must be key=value, got {p!r}")
        k, v = p.split("=", 1)
        # best-effort typing: int, float, bool, else str
        out[k] = _coerce(v)
    return out


def _coerce(v: str):  # noqa: ANN202
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


def cmd_spawn(args: argparse.Namespace) -> int:
    from modules.strategy_harness import (
        TemplateLoader,
        compute_instance_id,
        spawn_instance,
        write_overrides,
    )

    engine = _engine(args.db)
    # Resolve the template path: manifest mapping first, else desk/strategies/<id>.
    template_path = REPO_ROOT / "desk" / "strategies" / args.strategy
    if not template_path.is_dir():
        print(f"ERROR: template not found: {template_path}", file=sys.stderr)
        return 2
    # Pre-flight: account must exist.
    with Session(engine) as s:
        if s.get(Account, args.account) is None:
            print(
                f"ERROR: account '{args.account}' not in platform.db — add-account first",
                file=sys.stderr,
            )
            return 1
        strat = s.get(Strategy, args.strategy)
        if strat is None:
            print(
                f"ERROR: strategy '{args.strategy}' not registered — register-template first",
                file=sys.stderr,
            )
            return 1
        magic_base = strat.magic_base
    try:
        loaded = TemplateLoader().load(template_path)
        overrides = _parse_overrides(args.override)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    instance_id = compute_instance_id(args.strategy, magic_base, args.account, args.run_tag)
    instance_root = REPO_ROOT / "desk" / "instances"
    if overrides:
        write_overrides(engine, instance_id, overrides)
    try:
        spawned = spawn_instance(
            loaded_template=loaded,
            instance_root=instance_root,
            account_id=args.account,
            run_tag=args.run_tag,
            engine=engine,
        )
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: spawn failed: {e}", file=sys.stderr)
        return 1
    print(f"[OK] spawned {spawned.instance_id} (magic={spawned.magic})")
    if overrides:
        print(f"     overrides: {overrides}")
    return 0


def cmd_despawn(args: argparse.Namespace) -> int:
    from modules.strategy_harness import despawn_instance

    engine = _engine(args.db)
    instance_root = REPO_ROOT / "desk" / "instances"
    removed = despawn_instance(
        instance_id=args.instance, instance_root=instance_root, engine=engine
    )
    print(
        f"[OK] despawned {args.instance}"
        if removed
        else f"[--] nothing to despawn for {args.instance} (already gone)"
    )
    return 0


# ---------- reconcile ----------


def cmd_reconcile(args: argparse.Namespace) -> int:
    from modules.deployment import ManifestError, load_manifest, reconcile

    engine = _engine(args.db)
    instance_root = REPO_ROOT / "desk" / "instances"
    try:
        manifest = load_manifest(args.manifest, repo_root=REPO_ROOT)
    except ManifestError as e:
        print(f"ERROR: manifest invalid: {e}", file=sys.stderr)
        return 2
    result = reconcile(
        manifest,
        platform_engine=engine,
        instance_root=instance_root,
        repo_root=REPO_ROOT,
        dry_run=args.dry_run,
        prune=args.prune,
        force_prune=args.force_prune,
    )
    print(result.summary())
    for iid in result.spawned:
        print(f"  + spawn   {iid}")
    for iid in result.despawned:
        print(f"  - despawn {iid}")
    for iid in result.kept:
        print(f"  = keep    {iid}  (not in manifest)")
    for aid in result.accounts_created:
        print(f"  + account {aid}")
    return 0


# ---------- parser ----------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="desk-cli", description="Platform control surface (Phase 9.F)")
    p.add_argument(
        "--db",
        type=Path,
        default=None,
        help="platform.db (default: the running brain's root, else the paper-pilot root)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("add-account", help="add an Account row (MUSTDO #9)")
    a.add_argument("--account-id", dest="account_id", required=True)
    a.add_argument("--broker", required=True)
    a.add_argument("--account-type", dest="account_type", required=True, help="paper | demo | live")
    a.add_argument("--login", type=int, default=None)
    a.add_argument("--server", default=None)
    a.add_argument("--mt5-path", dest="mt5_path", default=None)
    a.add_argument("--daily-dd-budget-pct", dest="daily_dd_budget_pct", type=float, default=5.0)
    a.set_defaults(func=cmd_add_account)

    li = sub.add_parser("list", help="list accounts / strategies / instances")
    li.add_argument(
        "what", nargs="?", default="all", choices=["accounts", "strategies", "instances", "all"]
    )
    li.set_defaults(func=cmd_list)

    sp = sub.add_parser("spawn", help="spawn one instance")
    sp.add_argument("--strategy", required=True)
    sp.add_argument("--account", required=True)
    sp.add_argument("--run-tag", dest="run_tag", required=True)
    sp.add_argument("--override", action="append", help="bucket-B override key=value (repeatable)")
    sp.set_defaults(func=cmd_spawn)

    ds = sub.add_parser("despawn", help="despawn one instance")
    ds.add_argument("--instance", required=True)
    ds.set_defaults(func=cmd_despawn)

    rc = sub.add_parser("reconcile", help="apply a deployment manifest")
    rc.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    rc.add_argument("--dry-run", action="store_true")
    rc.add_argument(
        "--prune",
        action="store_true",
        help="also despawn instances the manifest does not list (default: keep them)",
    )
    rc.add_argument(
        "--force-prune",
        action="store_true",
        help="with --prune, also despawn instances on demo/live accounts",
    )
    rc.set_defaults(func=cmd_reconcile)

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    explicit = args.db
    args.db, reason = resolve_db(explicit)
    if explicit is None:
        # Say which database this acted on: the old silent default made an empty
        # root look like an empty platform.
        print(f"platform.db: {args.db}  ({reason})", file=sys.stderr)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
