"""Instance spawner — clone a strategy template into a runtime instance folder.

Per doctrine STRATEGY_TEMPLATE_GUIDE §2:
  desk/instances/<strategy_id>.<magic>.<account_id>.<run_tag>/
  ├── strategy.py            ← COPY from template (not symlink)
  ├── (runtime support copied too: signal/, execution/, vendor/, data files —
  │   everything except tests/docs/template metadata; see _SKIP_* below)
  ├── config.json            ← effective config (default + bucket-B overrides)
  ├── state.json             ← runtime state (created lazily on first save)
  ├── state.prev.json
  └── logs/

DB = source of truth for bucket-B overrides; config.json is a cached
snapshot (per Phase 4 design decision 2026-05-11). Spawner reads DB,
writes filesystem.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import Instance, InstanceOverride
from errors.taxonomy import PersistentError

from .loader import LoadedTemplate

_log = logging.getLogger(__name__)

# Instance ids become DIRECTORY names and are also accepted from a bus topic
# (`strategy.despawn_request.<id>`). Validate every segment before it reaches
# `Path(...) / id`: an absolute path or `..` must never be joinable (audit C5).
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_INSTANCE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class InstanceSpawnError(PersistentError):
    """Spawn failed — filesystem error or override violation."""


# A template folder is both an authoring repo and the runtime source. The instance
# folder only needs what the strategy reads at runtime, so dev-only entries are left
# behind: tests/docs/caches, template metadata (the instance gets a generated
# config.json instead) and every *.md note. Everything else — `signal/`,
# `execution/`, a bundled `vendor/` evaluator, `.claude_cache/`, data files — is
# copied, because a strategy that resolves such a path relative to its own file
# (`_HERE`) would otherwise fail at init() with a bare ModuleNotFoundError.
_SKIP_DIRS = {"__pycache__", "docs", "tests", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_SKIP_FILES = {"module.json", "default_config.json", "strategy.py"}
_SKIP_SUFFIXES = {".md"}


@dataclass(frozen=True)
class SpawnedInstance:
    """Result of a successful instance spawn."""

    instance_id: str
    instance_path: Path
    effective_config: dict[str, Any]
    magic: int  # Phase 9 (D2): the unique per-instance broker tag


# Phase 9 (D2): per-instance magic band. Each template family reserves a band of
# `MAGIC_BAND_SIZE` magics around its `magic_base`: instance magics are
# `magic_base * MAGIC_BAND_SIZE + N` for N in 1..MAGIC_BAND_SIZE-1. With
# MAGIC_BAND_SIZE=1000, base 18001 -> 18001001..18001999 (well within int32). The
# base itself (18001) never tags a live order; N starts at 1 so base != any instance.
MAGIC_BAND_SIZE = 1000
MAGIC_INT32_MAX = 2_147_483_647


def compute_instance_id(strategy_id: str, magic_base: int, account_id: str, run_tag: str) -> str:
    """Model-B naming: `<strategy_id>.<magic_base>.<account_id>.<run_tag>`.

    The id-slot holds the template's STABLE `magic_base` (not the per-instance
    magic) so the instance_id is stable across respawn and the reconciler stays
    idempotent. The unique per-instance broker magic lives on the Instance row.

    Every segment is validated: the result is used as a directory name, and
    `run_tag`/`account_id` come from a bus payload (audit C5).
    """
    for value, label in (
        (strategy_id, "strategy_id"),
        (account_id, "account_id"),
        (run_tag, "run_tag"),
    ):
        if not _SAFE_SEGMENT.match(value):
            raise InstanceSpawnError(
                f"unsafe {label} {value!r}: only letters, digits, '_' and '-' are allowed",
                context={label: value},
            )
    return f"{strategy_id}.{magic_base}.{account_id}.{run_tag}"


def instance_dir(instance_root: Path, instance_id: str) -> Path:
    """Resolve `<instance_root>/<instance_id>` and refuse anything that escapes.

    Single place where an instance id becomes a path: used by spawn, despawn and
    the reconciler, so the traversal guard cannot be forgotten at one call site.
    """
    root = Path(instance_root).resolve()
    if not _SAFE_INSTANCE_ID.match(instance_id or ""):
        raise InstanceSpawnError(
            f"unsafe instance_id {instance_id!r}",
            context={"instance_id": instance_id},
        )
    path = (root / instance_id).resolve()
    if path.parent != root:
        raise InstanceSpawnError(
            f"instance_id {instance_id!r} resolves outside {root}",
            context={"instance_id": instance_id, "resolved": str(path)},
        )
    return path


def allocate_instance_magic(engine: Engine, magic_base: int) -> int:
    """Allocate the next free per-instance magic in a template family's band.

    Monotonic within the band: scans existing `instances.magic` rows in
    `[base*BAND+1, base*BAND+BAND-1]`, returns the lowest unused. Collision-free
    (DB UNIQUE on instances.magic is the backstop), survives restart (reads DB).

    Raises InstanceSpawnError if the band is exhausted or would exceed int32.
    """
    band_start = magic_base * MAGIC_BAND_SIZE + 1
    band_end = magic_base * MAGIC_BAND_SIZE + (MAGIC_BAND_SIZE - 1)
    if band_end > MAGIC_INT32_MAX:
        raise InstanceSpawnError(
            "magic_base too large: instance-magic band exceeds int32",
            context={"magic_base": magic_base, "band_end": band_end},
        )
    with Session(engine) as session:
        used = set(
            session.execute(
                select(Instance.magic).where(
                    Instance.magic >= band_start, Instance.magic <= band_end
                )
            )
            .scalars()
            .all()
        )
    for candidate in range(band_start, band_end + 1):
        if candidate not in used:
            return candidate
    raise InstanceSpawnError(
        f"instance-magic band exhausted for magic_base {magic_base} "
        f"({MAGIC_BAND_SIZE - 1} instances max)",
        context={"magic_base": magic_base, "used_count": len(used)},
    )


def spawn_instance(
    *,
    loaded_template: LoadedTemplate,
    instance_root: Path,
    account_id: str,
    run_tag: str,
    engine: Engine,
    allow_existing: bool = False,
) -> SpawnedInstance:
    """Create a runtime instance folder + DB row for a strategy template.

    Side effects:
      - Creates `instance_root/<instance_id>/` folder
      - Copies strategy.py from template
      - Copies the template's runtime support (signal/, execution/, vendor/, data
        files); dev-only entries (tests/, docs/, *.md, module.json) stay behind
      - Writes effective config.json
      - Inserts Instance row in platform.db.instances

    Returns SpawnedInstance with paths + effective config.

    Raises InstanceSpawnError on:
      - Template missing strategy.py (loader should have caught this earlier)
      - Existing instance with same instance_id (use re-spawn API later)
      - DB FK or PK violation
    """
    mj = loaded_template.module_json
    instance_id = compute_instance_id(mj.name, mj.magic_base, account_id, run_tag)
    instance_path = instance_dir(instance_root, instance_id)

    folder_exists = instance_path.exists()
    if folder_exists and not allow_existing:
        raise InstanceSpawnError(
            f"Instance folder already exists: {instance_path}",
            context={"instance_id": instance_id},
        )

    # Phase 9 (D2): reuse the persisted per-instance magic if this instance_id
    # already has a DB row (rehydration / partial-state respawn); otherwise
    # allocate a fresh one from the family band. This keeps an instance's broker
    # tag stable across restarts so open MT5 positions stay attributable.
    with Session(engine) as session:
        existing = session.get(Instance, instance_id)
        instance_magic = existing.magic if existing is not None else None
    if instance_magic is None:
        instance_magic = allocate_instance_magic(engine, mj.magic_base)

    # Filesystem prep — only on a FRESH spawn. On an allow_existing RELOAD
    # (10.G: apply an edited bucket-B param like risk_per_trade_pct) the folder,
    # strategy.py and state.json stay put + the magic is reused — only config.json
    # is regenerated below, so sizing re-derives without orphaning open positions.
    if not folder_exists:
        instance_path.mkdir(parents=True, exist_ok=False)
        (instance_path / "logs").mkdir(exist_ok=True)

        src = loaded_template.template_path
        src_file = src / "strategy.py"
        if not src_file.is_file():
            raise InstanceSpawnError(
                "Template missing required file: strategy.py",
                context={"template_path": str(src), "missing": "strategy.py"},
            )
        shutil.copy2(src_file, instance_path / "strategy.py")
        for entry in sorted(src.iterdir()):
            if entry.name in _SKIP_FILES or entry.name in _SKIP_DIRS:
                continue
            if entry.suffix in _SKIP_SUFFIXES:
                continue
            if entry.is_dir():
                shutil.copytree(
                    entry,
                    instance_path / entry.name,
                    ignore=shutil.ignore_patterns(*_SKIP_DIRS, "*.pyc"),
                )
            elif entry.is_file():
                shutil.copy2(entry, instance_path / entry.name)

    # Build effective config — DB overrides on top of default bucket-B.
    # (Re)written on every call so an allow_existing reload picks up edits.
    overrides = _read_overrides(engine, instance_id)
    effective = _compose_effective_config(loaded_template, overrides)
    effective["_meta"] = {
        "instance_id": instance_id,
        "template_version": mj.template_version,
        "spawned_at": datetime.now(tz=UTC).isoformat(),
    }
    (instance_path / "config.json").write_text(json.dumps(effective, indent=2), encoding="utf-8")

    # DB row (upsert — a prior rehydration row may exist with the same magic)
    with Session(engine) as session:
        row = session.get(Instance, instance_id)
        if row is None:
            row = Instance(
                instance_id=instance_id,
                strategy_id=mj.name,
                account_id=account_id,
                run_tag=run_tag,
                magic=instance_magic,
                instance_path=str(instance_path),
                status="stopped",
                created_at=datetime.now(tz=UTC),
            )
            session.add(row)
        else:
            row.magic = instance_magic
            row.instance_path = str(instance_path)
        session.commit()

    _log.info("Spawned instance %s at %s (magic=%d)", instance_id, instance_path, instance_magic)
    return SpawnedInstance(
        instance_id=instance_id,
        instance_path=instance_path,
        effective_config=effective,
        magic=instance_magic,
    )


def despawn_instance(
    *,
    instance_id: str,
    instance_root: Path,
    engine: Engine,
) -> bool:
    """Tear down a spawned instance: remove its folder + DB row + override rows.

    The CALLER is responsible for stopping the running strategy first (e.g.
    `orchestrator.stop_instance`) — this function only removes persisted state.

    Idempotent: safe to call when the folder and/or rows are already gone.
    Returns True if anything was removed, False if nothing existed.

    Removes:
      - `instance_root/<instance_id>/` folder (recursively)
      - `platform.db.instances` row for `instance_id`
      - all `platform.db.instance_overrides` rows for `instance_id`

    Raises InstanceSpawnError only on an unexpected filesystem error.
    """
    removed = False
    instance_path = instance_dir(instance_root, instance_id)

    if instance_path.exists():
        try:
            shutil.rmtree(instance_path)
            removed = True
        except OSError as e:
            raise InstanceSpawnError(
                f"Failed to remove instance folder: {instance_path}",
                context={"instance_id": instance_id},
                cause=e,
            ) from e

    with Session(engine) as session:
        inst = session.get(Instance, instance_id)
        if inst is not None:
            session.delete(inst)
            removed = True
        ov_rows = (
            session.execute(
                select(InstanceOverride).where(InstanceOverride.instance_id == instance_id)
            )
            .scalars()
            .all()
        )
        for row in ov_rows:
            session.delete(row)
            removed = True
        session.commit()

    if removed:
        _log.info("Despawned instance %s (folder + DB rows removed)", instance_id)
    return removed


def write_overrides(engine: Engine, instance_id: str, overrides: dict[str, Any]) -> None:
    """Persist bucket-B overrides as InstanceOverride rows BEFORE spawn.

    Scalars are wrapped in `{"v": ...}` (the JSON-column convention `_read_overrides`
    unwraps). Existing rows for the same (instance_id, param_key) are replaced so the
    call is idempotent. Empty `overrides` is a no-op.
    """
    if not overrides:
        return
    with Session(engine) as session:
        for key, value in overrides.items():
            existing = session.get(InstanceOverride, (instance_id, key))
            wrapped = {"v": value}
            if existing is not None:
                existing.param_value = wrapped
                existing.updated_at = datetime.now(tz=UTC)
            else:
                session.add(
                    InstanceOverride(
                        instance_id=instance_id,
                        param_key=key,
                        param_value=wrapped,
                    )
                )
        session.commit()


def _read_overrides(engine: Engine, instance_id: str) -> dict[str, Any]:
    """Read all InstanceOverride rows for an instance; returns dict of
    param_key → param_value (stripped of {"v": ...} wrapper if used).
    """
    with Session(engine) as session:
        rows = (
            session.execute(
                select(InstanceOverride).where(InstanceOverride.instance_id == instance_id)
            )
            .scalars()
            .all()
        )
    out: dict[str, Any] = {}
    for r in rows:
        v = r.param_value
        # We optionally wrap scalars in {"v": x} since JSON column expects dict
        if isinstance(v, dict) and set(v.keys()) == {"v"}:
            out[r.param_key] = v["v"]
        else:
            out[r.param_key] = v
    return out


_RESERVED_CONFIG_KEYS = frozenset(
    {"schema_version", "bucket_a_locked", "bucket_b_overrideable", "claude_consults", "_meta"}
)


def _compose_effective_config(loaded: LoadedTemplate, overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge default_config + bucket-B overrides. Bucket-A overrides
    are rejected with InstanceSpawnError.
    """
    dc = loaded.default_config
    bucket_a_keys = {k for k in dc.bucket_a_locked if k != "_comment"}
    for key in overrides:
        if key in bucket_a_keys:
            raise InstanceSpawnError(
                f"InstanceOverride attempts to set bucket-A locked key: {key!r}",
                context={"locked_key": key, "bucket_a_keys": sorted(bucket_a_keys)},
            )

    effective_bucket_b = dict(dc.bucket_b_overrideable)
    effective_bucket_b.update(overrides)

    # A template's own block (`template_extras`) is hoisted to the top level so the
    # strategy reads `self.config["my_block"]` — but it may not shadow the keys the
    # platform owns, or the instance config would mean two things at once.
    clashes = sorted(set(dc.template_extras) & _RESERVED_CONFIG_KEYS)
    if clashes:
        raise InstanceSpawnError(
            f"default_config.json template_extras may not define reserved keys: {clashes}",
            context={"reserved_keys": sorted(_RESERVED_CONFIG_KEYS)},
        )
    # `_comment` is documentation for whoever edits the template, not config.
    extras = {k: v for k, v in dc.template_extras.items() if k != "_comment"}

    return {
        "schema_version": dc.schema_version,
        "bucket_a_locked": dict(dc.bucket_a_locked),
        "bucket_b_overrideable": effective_bucket_b,
        "claude_consults": dc.claude_consults.model_dump(),
        **extras,
    }
