"""Deployment manifest — desired-state model + loader + validation.

The manifest (`desk/deployment/manifest.json`) declares the desired running set:
which templates exist, which accounts to ensure, and which instances should run
(strategy + account + run_tag + bucket-B overrides). It is git-tracked and MUST
NOT contain secrets — broker logins live in credentials.db via DPAPI.

This module is PURE: schema validation + internal consistency + template-path
existence. It does NOT touch the database — DB-dependent checks (strategy
registered, account_type vs platform.db) live in the reconciler (8f.3), which is
the only component that mutates state.

Schema (schema_version=1):
    {
      "schema_version": 1,
      "templates": {"v2-btc-simpel": "desk/strategies/v2-btc-simpel"},
      "accounts": [
        {"account_id": "ic_demo_5", "broker": "ic_markets", "account_type": "paper"}
      ],
      "instances": [
        {"strategy_id": "v2-btc-simpel", "account_id": "ic_demo_5",
         "run_tag": "v10", "overrides": {}}
      ]
    }

Per PHASE8F_RUNTIME_HARNESS.md §4.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from errors.taxonomy import ConfigError


class ManifestError(ConfigError):
    """Manifest invalid — bad JSON, schema mismatch, or internal inconsistency."""


# ---------- Pydantic schema ----------


class ManifestAccount(BaseModel):
    """One account to ensure exists in platform.db.accounts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account_id: str = Field(min_length=1, max_length=64)
    broker: str = Field(min_length=1, max_length=32)  # ic_markets, ftmo, pepperstone, paper
    account_type: Literal["paper", "demo", "live"]
    daily_dd_budget_pct: float = Field(default=5.0, gt=0, le=100.0)
    # Phase 10 (10.E): the account's known nominal funded balance → static total-DD
    # floor anchor (config-first). None = gate uses the observed first-poll equity.
    initial_balance_usd: float | None = Field(default=None, gt=0)
    comment: str | None = Field(default=None, alias="_comment")


class ManifestInstance(BaseModel):
    """One desired instance. instance_id is derived (strategy.magic.account.run_tag)
    by the reconciler — the manifest carries the human-meaningful parts only.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_id: str = Field(min_length=1, max_length=64)
    account_id: str = Field(min_length=1, max_length=64)
    run_tag: str = Field(min_length=1, max_length=32)
    # Bucket-B overrides — free-form (validated against the template's bucket_b
    # at spawn time by the existing instance_spawner). Stored as InstanceOverride
    # rows (with the {"v": ...} wrapper) by the reconciler.
    overrides: dict = Field(default_factory=dict)
    comment: str | None = Field(default=None, alias="_comment")


class DeploymentManifest(BaseModel):
    """The full desired-state manifest. `extra="forbid"` so typos surface loudly.

    `_comment` keys are allowed at every level (matching the project's JSON-config
    convention, e.g. default_config.json) via an aliased optional `comment` field.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_version: Literal[1] = 1
    templates: dict[str, str] = Field(default_factory=dict)  # strategy_id -> template path
    accounts: list[ManifestAccount] = Field(default_factory=list)
    instances: list[ManifestInstance] = Field(default_factory=list)
    comment: str | None = Field(default=None, alias="_comment")

    # ---------- Derived views ----------

    def account_ids(self) -> set[str]:
        return {a.account_id for a in self.accounts}

    def account_by_id(self, account_id: str) -> ManifestAccount | None:
        for a in self.accounts:
            if a.account_id == account_id:
                return a
        return None

    def template_dirs(self, repo_root: Path) -> dict[str, Path]:
        """Resolve `templates` to absolute paths for SpawnConfig.template_dirs.

        Manifest paths are relative to the repo root (the parent of `desk/`).
        Absolute paths in the manifest are passed through unchanged.
        """
        out: dict[str, str] = {}
        resolved: dict[str, Path] = {}
        for sid, rel in self.templates.items():
            p = Path(rel)
            resolved[sid] = p if p.is_absolute() else (repo_root / p)
            out[sid] = str(resolved[sid])
        return resolved


# ---------- Loader + validation ----------


def load_manifest(path: str | Path, *, repo_root: Path | None = None) -> DeploymentManifest:
    """Read + validate a manifest.json file.

    Validates: JSON parses, schema matches, internal consistency (every instance's
    strategy_id is a known template; every instance's account_id is declared; no
    duplicate (strategy_id, account_id, run_tag); template paths exist on disk).

    `repo_root` is used to resolve relative template paths for the existence check
    (default: inferred as the parent of `desk/`, i.e. three levels above this file:
    .../desk/code/modules/deployment/manifest.py -> repo root). Pass an explicit
    root in tests.

    Raises ManifestError on any failure.
    """
    p = Path(path)
    if not p.is_file():
        raise ManifestError("Manifest file not found", context={"path": str(p)})

    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ManifestError("Manifest is not valid JSON", context={"path": str(p)}, cause=e) from e

    try:
        manifest = DeploymentManifest.model_validate(raw)
    except ValidationError as e:
        raise ManifestError(
            "Manifest failed schema validation", context={"path": str(p), "errors": e.errors()}
        ) from e

    root = repo_root if repo_root is not None else _infer_repo_root()
    _validate_consistency(manifest, root)
    return manifest


def _infer_repo_root() -> Path:
    # .../desk/code/modules/deployment/manifest.py
    #  parents[0]=deployment [1]=modules [2]=code [3]=desk [4]=repo root
    return Path(__file__).resolve().parents[4]


def _validate_consistency(manifest: DeploymentManifest, repo_root: Path) -> None:
    template_ids = set(manifest.templates)
    account_ids = manifest.account_ids()

    # Template paths must exist on disk (catch typos / un-vendored templates early).
    for sid, abs_path in manifest.template_dirs(repo_root).items():
        if not abs_path.is_dir():
            raise ManifestError(
                "Template path does not exist",
                context={"strategy_id": sid, "path": str(abs_path)},
            )

    # Duplicate account_ids are a config error.
    seen_accounts: set[str] = set()
    for a in manifest.accounts:
        if a.account_id in seen_accounts:
            raise ManifestError(
                "Duplicate account_id in manifest", context={"account_id": a.account_id}
            )
        seen_accounts.add(a.account_id)

    seen_instances: set[tuple[str, str, str]] = set()
    for inst in manifest.instances:
        if inst.strategy_id not in template_ids:
            raise ManifestError(
                "Instance references unknown strategy_id (not in templates)",
                context={"strategy_id": inst.strategy_id, "known": sorted(template_ids)},
            )
        if inst.account_id not in account_ids:
            raise ManifestError(
                "Instance references undeclared account_id (not in accounts)",
                context={"account_id": inst.account_id, "known": sorted(account_ids)},
            )
        key = (inst.strategy_id, inst.account_id, inst.run_tag)
        if key in seen_instances:
            raise ManifestError(
                "Duplicate instance (strategy_id, account_id, run_tag)",
                context={
                    "strategy_id": inst.strategy_id,
                    "account_id": inst.account_id,
                    "run_tag": inst.run_tag,
                },
            )
        seen_instances.add(key)
