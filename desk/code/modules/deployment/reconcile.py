"""Reconcile a deployment manifest against actual platform state (Phase 8f.3).

The reconciler is the single place that turns desired state (the manifest) into
real state (platform.db rows + instance folders). It diffs and applies:

  - `to_spawn`     desired, not present  -> ensure account + write overrides + spawn
  - `to_despawn`   present, not desired  -> stop (hook) + despawn (folder + rows)
  - `unchanged`    present and desired   -> left as-is (idempotent re-run = no-op)

"Present" = an `Instance` row exists in platform.db. The manifest is treated as the
FULL desired state: any instance row NOT in the manifest is despawned.

This same operation is the boot-time rehydration path: `desk_run` calls `reconcile`
at startup, which re-spawns the manifest's instances; `orchestrator.start_instance`
(invoked via `spawn_hook`) restores each instance's state.json on top of init.

The reconciler does NOT import the bus or the orchestrator. Callers that want live
registration pass optional hooks:
  - `spawn_hook(spawned, loaded)`   called after each spawn (e.g. register + start)
  - `despawn_hook(instance_id)`     called before each despawn (e.g. stop_instance)

Pure DB+disk reconcile (hooks=None) is fully unit-testable without a running bus.

Per PHASE8F_RUNTIME_HARNESS.md §6.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import Account, Instance
from errors.taxonomy import PersistentError
from modules.strategy_harness import (
    LoadedTemplate,
    TemplateLoader,
    compute_instance_id,
    despawn_instance,
    spawn_instance,
    write_overrides,
)

from .manifest import DeploymentManifest, ManifestInstance

if TYPE_CHECKING:
    from modules.strategy_harness import SpawnedInstance

_log = logging.getLogger(__name__)


class ReconcileError(PersistentError):
    """Reconcile failed — template load error, unknown strategy, or spawn failure."""


SpawnHook = Callable[["SpawnedInstance", LoadedTemplate], None]
DespawnHook = Callable[[str], None]


@dataclass(frozen=True)
class DesiredInstance:
    """A manifest instance resolved to its computed instance_id + loaded template."""

    instance_id: str
    manifest_instance: ManifestInstance
    loaded_template: LoadedTemplate


@dataclass
class ReconcileResult:
    """What reconcile did (or would do, in dry-run)."""

    spawned: list[str] = field(default_factory=list)
    despawned: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    accounts_created: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # running but not in the manifest
    dry_run: bool = False

    def summary(self) -> str:
        verb = "would " if self.dry_run else ""
        return (
            f"reconcile: {verb}spawn {len(self.spawned)}, {verb}despawn "
            f"{len(self.despawned)}, unchanged {len(self.unchanged)}, "
            f"kept {len(self.kept)}, accounts created {len(self.accounts_created)}"
        )


def _load_templates(
    manifest: DeploymentManifest, repo_root: Path, loader: TemplateLoader
) -> dict[str, LoadedTemplate]:
    out: dict[str, LoadedTemplate] = {}
    for sid, path in manifest.template_dirs(repo_root).items():
        try:
            out[sid] = loader.load(path)
        except Exception as e:  # noqa: BLE001 — wrap any loader failure
            raise ReconcileError(
                f"Failed to load template {sid!r} from {path}",
                context={"strategy_id": sid, "path": str(path)},
                cause=e,
            ) from e
    return out


def _desired_instances(
    manifest: DeploymentManifest, templates: dict[str, LoadedTemplate]
) -> dict[str, DesiredInstance]:
    desired: dict[str, DesiredInstance] = {}
    for inst in manifest.instances:
        loaded = templates[inst.strategy_id]  # validated to exist by manifest loader
        iid = compute_instance_id(
            loaded.module_json.name, loaded.module_json.magic_base, inst.account_id, inst.run_tag
        )
        desired[iid] = DesiredInstance(
            instance_id=iid, manifest_instance=inst, loaded_template=loaded
        )
    return desired


def _ensure_accounts(manifest: DeploymentManifest, engine: Engine, *, dry_run: bool) -> list[str]:
    created: list[str] = []
    with Session(engine) as session:
        for acc in manifest.accounts:
            existing = session.get(Account, acc.account_id)
            if existing is not None:
                continue
            created.append(acc.account_id)
            if not dry_run:
                session.add(
                    Account(
                        account_id=acc.account_id,
                        broker=acc.broker,
                        account_type=acc.account_type,
                        status="active",
                        daily_dd_budget_pct=acc.daily_dd_budget_pct,
                        created_at=datetime.now(tz=UTC),
                    )
                )
        if not dry_run:
            session.commit()
    return created


def _current_instance_ids(engine: Engine) -> set[str]:
    with Session(engine) as session:
        rows = session.execute(select(Instance.instance_id)).scalars().all()
    return set(rows)


def _current_instance_types(engine: Engine) -> dict[str, str]:
    """instance_id -> account_type ('' when the account row is missing)."""
    with Session(engine) as session:
        rows = session.execute(
            select(Instance.instance_id, Account.account_type).join(
                Account, Account.account_id == Instance.account_id, isouter=True
            )
        ).all()
    return {iid: (atype or "") for iid, atype in rows}


def reconcile(
    manifest: DeploymentManifest,
    *,
    platform_engine: Engine,
    instance_root: Path,
    repo_root: Path,
    template_loader: TemplateLoader | None = None,
    spawn_hook: SpawnHook | None = None,
    despawn_hook: DespawnHook | None = None,
    dry_run: bool = False,
    prune: bool = False,
    force_prune: bool = False,
) -> ReconcileResult:
    """Make platform state match the manifest. Returns what was (or would be) done.

    The manifest is a *partial* desired state by default: instances it does not
    mention are KEPT. `prune=True` turns it into the full desired state; even then
    demo/live instances are only despawned with `force_prune=True`, because
    despawning one deletes its `state.json` and turns any open broker position into
    an orphan that the reconciler then closes (audit H8).

    Steps:
      1. Load every template referenced by the manifest (gives magic_base for instance_id).
      2. Ensure an Account row exists for each manifest account.
      3. Compute desired instance_ids; read current instance_ids from platform.db.
      4. Despawn current-not-desired (stop via hook first), spawn desired-not-current
         (write overrides, then spawn_instance, then register via hook).
      5. Leave already-present instances untouched (idempotent).

    `dry_run=True` computes the plan without mutating anything (no hooks called).
    """
    loader = template_loader or TemplateLoader()
    instance_root = Path(instance_root)
    templates = _load_templates(manifest, repo_root, loader)
    desired = _desired_instances(manifest, templates)

    result = ReconcileResult(dry_run=dry_run)
    result.accounts_created = _ensure_accounts(manifest, platform_engine, dry_run=dry_run)

    current = _current_instance_ids(platform_engine)
    desired_ids = set(desired)

    to_spawn = sorted(desired_ids - current)
    candidates = sorted(current - desired_ids)
    to_despawn: list[str] = []
    kept: list[str] = []
    if prune:
        types = _current_instance_types(platform_engine)
        for iid in candidates:
            if types.get(iid) in ("demo", "live") and not force_prune:
                _log.warning(
                    "reconcile: keeping %s (account type %r) — pass force_prune to despawn "
                    "a live-account instance",
                    iid,
                    types.get(iid),
                )
                kept.append(iid)
            else:
                to_despawn.append(iid)
    else:
        kept = candidates
    unchanged = sorted(desired_ids & current)
    result.unchanged = unchanged
    result.kept = kept

    # --- Despawn first (frees names + accounts before re-spawn) ---
    for iid in to_despawn:
        if dry_run:
            result.despawned.append(iid)
            continue
        if despawn_hook is not None:
            try:
                despawn_hook(iid)
            except Exception as e:  # noqa: BLE001 — stop is best-effort
                _log.warning("despawn_hook failed for %s: %s", iid, e)
        despawn_instance(instance_id=iid, instance_root=instance_root, engine=platform_engine)
        result.despawned.append(iid)

    # --- Spawn desired-not-present ---
    for iid in to_spawn:
        di = desired[iid]
        if dry_run:
            result.spawned.append(iid)
            continue
        # Robustness: a leftover folder without a DB row (partial prior state)
        # would make spawn_instance raise. Clean it first so reconcile is idempotent.
        if (instance_root / iid).exists():
            despawn_instance(instance_id=iid, instance_root=instance_root, engine=platform_engine)
        write_overrides(platform_engine, iid, di.manifest_instance.overrides)
        try:
            spawned = spawn_instance(
                loaded_template=di.loaded_template,
                instance_root=instance_root,
                account_id=di.manifest_instance.account_id,
                run_tag=di.manifest_instance.run_tag,
                engine=platform_engine,
            )
        except Exception as e:  # noqa: BLE001
            raise ReconcileError(
                f"Spawn failed for {iid}", context={"instance_id": iid}, cause=e
            ) from e
        if spawn_hook is not None:
            try:
                spawn_hook(spawned, di.loaded_template)
            except Exception as e:  # noqa: BLE001 — registration is caller's concern
                _log.warning("spawn_hook failed for %s: %s", iid, e)
        result.spawned.append(iid)

    _log.info("%s", result.summary())
    return result
