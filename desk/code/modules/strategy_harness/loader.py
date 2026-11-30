"""Strategy template loader.

Reads + validates a strategy template folder:
  desk/strategies/<name>/
  ├── module.json
  ├── default_config.json
  └── strategy.py    ← must expose exactly one StrategyBase subclass

Validation:
  1. module.json — schema (Pydantic)
  2. default_config.json — schema (Pydantic) + bucket_a/bucket_b structure
  3. strategy.py — imports cleanly, defines exactly one StrategyBase subclass
  4. Class attributes (name, magic, template_version) match module.json
  5. interface_version matches platform-supported list

Errors raise `TemplateLoaderError`. Use `TemplateLoader.register()` to persist
the loaded template into `platform.db.strategies` (status=draft by default).

Per doctrine STRATEGY_TEMPLATE_GUIDE.md §2-3.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import Strategy
from errors.taxonomy import PersistentError

from .strategy_base import StrategyBase

# Phase 6d.3 (2026-05-13): bumped 1 → 2 BREAKING. v1 templates must migrate.
# v2 adds:
#   - StrategyBase.on_position_update(event) as required abstract method
#   - AccountHandle.place_order returns PendingFill (was: Fill | Reject)
#   - Fill/Reject events flow through on_position_update, no longer synchronous
# Migration: see STRATEGY_TEMPLATE_GUIDE.md §interface_v1_to_v2 (post-6d.7).
SUPPORTED_INTERFACE_VERSIONS: tuple[int, ...] = (2,)


class TemplateLoaderError(PersistentError):
    """Template invalid — schema, code, or attribute mismatch."""


# ---------- Pydantic schemas ----------


class ValidationInfo(BaseModel):
    model_config = ConfigDict(extra="allow")
    method: str = "none"
    folds_passed: str = ""
    research_path: str = ""


class SharedLibraryDep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module: str
    min_version: str


class ModuleJson(BaseModel):
    """`module.json` schema per doctrine §3."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    # Phase 9 (D2): family base, not a per-trade tag. Spawned instances get a
    # unique magic from a band around this base (see instance_spawner). Kept
    # small enough that base*1000+999 stays within int32.
    magic_base: int = Field(ge=1, le=2_000_000)
    template_version: str = Field(min_length=1)
    interface_version: int = Field(ge=1)
    description: str = Field(min_length=1)
    instruments: list[str] = Field(min_length=1)
    timeframes: list[str] = Field(min_length=1)
    deployment_mode: Literal["single_instrument", "instance_per_instrument", "multi_instrument"]
    supported_account_types: list[Literal["paper", "demo", "live"]] = Field(min_length=1)

    # Optional
    asset_class: str = ""
    strategy_type: str = ""
    validation: ValidationInfo | None = None
    shared_library_deps: list[SharedLibraryDep] = Field(default_factory=list)
    min_account_balance_usd: float = 0.0
    # Named config-variant presets: {"V11": {"entry_fib": 0.60}, ...}. Each value is a
    # bucket-B override-set. The UI spawn-form offers these as a "Variant" dropdown that
    # pre-fills the config box; the user can still tweak. Empty {} preset = the template
    # default (no overrides). Free-form dicts (validated against bucket_b at spawn time).
    variants: dict[str, dict] = Field(default_factory=dict)


class ClaudeConsultsBlock(BaseModel):
    model_config = ConfigDict(extra="allow")
    enabled: bool = False


class ClaudeConsults(BaseModel):
    model_config = ConfigDict(extra="allow")
    pre_trade: ClaudeConsultsBlock = Field(default_factory=ClaudeConsultsBlock)
    active_trade: ClaudeConsultsBlock = Field(default_factory=ClaudeConsultsBlock)


class DefaultConfigJson(BaseModel):
    """`default_config.json` schema per doctrine §3.

    bucket_a_locked + bucket_b_overrideable are free-form dicts —
    strategy-specific keys, validated at strategy-level tests.

    `template_extras` is the sanctioned place for a template's own top-level
    config block (a mode selector, an overlay) that is neither a bucket-A constant
    nor a bucket-B knob. It is copied into the instance config verbatim, so
    `self.config["my_block"]` works; unknown keys outside it stay forbidden, which
    is what catches a typo in `bucket_b_overrideable`.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(ge=1)
    bucket_a_locked: dict = Field(default_factory=dict)
    bucket_b_overrideable: dict = Field(default_factory=dict)
    claude_consults: ClaudeConsults = Field(default_factory=ClaudeConsults)
    template_extras: dict = Field(default_factory=dict)


# ---------- Loaded template ----------


@dataclass(frozen=True)
class LoadedTemplate:
    """In-memory result of a successful template load. Immutable."""

    template_path: Path
    module_json: ModuleJson
    default_config: DefaultConfigJson
    strategy_class: type[StrategyBase]


# ---------- Loader ----------


class TemplateLoader:
    """Loads + validates strategy templates from disk. Stateless — safe
    to use as a singleton or per-call.
    """

    def __init__(self, *, supported_interface_versions: tuple[int, ...] | None = None) -> None:
        self._supported_versions = supported_interface_versions or SUPPORTED_INTERFACE_VERSIONS

    def load(self, template_path: str | Path) -> LoadedTemplate:
        """Load + validate a strategy template folder.

        Raises TemplateLoaderError for any validation failure (missing
        files, schema mismatch, attribute drift, etc.).
        """
        path = Path(template_path).resolve()
        if not path.is_dir():
            raise TemplateLoaderError(
                f"Template path not a directory: {path}",
                context={"template_path": str(path)},
            )

        module_json = self._load_module_json(path)
        default_config = self._load_default_config(path)
        strategy_class = self._load_strategy_class(path, module_json.name)

        # Cross-checks: class attributes vs module.json
        self._validate_attribute_match(strategy_class, module_json)

        # Phase 7+ — validate shared_library_deps against installed versions.
        # Skip silently if `strategies._shared` is not importable (e.g. running
        # tests in a slimmed environment); in that case templates that don't
        # declare deps still load fine. Templates that DO declare deps will
        # raise ImportError naturally when their strategy.py imports the helper.
        self._validate_shared_library_deps(module_json)

        # Interface version supported?
        if module_json.interface_version not in self._supported_versions:
            iv = module_json.interface_version
            migration_hint = ""
            if iv == 1 and 2 in self._supported_versions:
                migration_hint = (
                    " Migrate by: (1) bump module.json interface_version to 2, "
                    "(2) implement Strategy.on_position_update(event) handling "
                    "FillEvent / CloseEvent / RejectedSignal isinstances, "
                    "(3) update place_order usage: returns PendingFill (no Fill "
                    "synchronously — read fill_price from FillEvent in "
                    "on_position_update). See STRATEGY_TEMPLATE_GUIDE.md."
                )
            raise TemplateLoaderError(
                f"interface_version {iv} not supported "
                f"(platform supports {self._supported_versions}).{migration_hint}",
                context={
                    "template": module_json.name,
                    "template_iv": iv,
                    "supported": list(self._supported_versions),
                },
            )

        return LoadedTemplate(
            template_path=path,
            module_json=module_json,
            default_config=default_config,
            strategy_class=strategy_class,
        )

    # ---------- Shared library validation (Phase 7+) ----------

    @staticmethod
    def _validate_shared_library_deps(module_json: ModuleJson) -> None:
        """Validate `shared_library_deps` against installed shared library versions.

        Imports `strategies._shared._versioning` lazily — if the shared library
        is not on the Python path (slimmed test environments), silently skip
        validation for templates with no deps. Templates with declared deps
        will fail at strategy.py import time when the helper itself can't be
        loaded, which is a clearer error than failing here.

        Raises TemplateLoaderError if any declared dep is unknown or version
        too old.
        """
        if not module_json.shared_library_deps:
            return  # no deps declared = no-op (covers dummy_strategy backwards compat)
        try:
            from strategies._shared._versioning import (
                UnknownHelperError,
                VersionMismatchError,
                validate_min_versions,
            )
        except ImportError:
            # Shared library not importable — defer to strategy.py import-time error.
            return
        deps_dicts = [
            {"module": d.module, "min_version": d.min_version}
            for d in module_json.shared_library_deps
        ]
        try:
            validate_min_versions(deps_dicts)
        except (UnknownHelperError, VersionMismatchError) as e:
            raise TemplateLoaderError(
                f"shared_library_deps validation failed for template '{module_json.name}': {e}",
                context={
                    "template": module_json.name,
                    "shared_library_deps": deps_dicts,
                },
            ) from e

    # ---------- File loaders ----------

    @staticmethod
    def _load_module_json(path: Path) -> ModuleJson:
        p = path / "module.json"
        if not p.is_file():
            raise TemplateLoaderError(
                f"module.json missing: {p}",
                context={"template_path": str(path)},
            )
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise TemplateLoaderError(
                f"module.json not valid JSON: {e}",
                context={"file": str(p)},
            ) from e
        try:
            return ModuleJson.model_validate(raw)
        except ValidationError as e:
            raise TemplateLoaderError(
                f"module.json schema invalid: {e.error_count()} errors",
                context={"file": str(p), "errors": e.errors()},
            ) from e

    @staticmethod
    def _load_default_config(path: Path) -> DefaultConfigJson:
        p = path / "default_config.json"
        if not p.is_file():
            raise TemplateLoaderError(
                f"default_config.json missing: {p}",
                context={"template_path": str(path)},
            )
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise TemplateLoaderError(
                f"default_config.json not valid JSON: {e}",
                context={"file": str(p)},
            ) from e
        try:
            return DefaultConfigJson.model_validate(raw)
        except ValidationError as e:
            raise TemplateLoaderError(
                f"default_config.json schema invalid: {e.error_count()} errors",
                context={"file": str(p), "errors": e.errors()},
            ) from e

    @staticmethod
    def _load_strategy_class(path: Path, template_name: str) -> type[StrategyBase]:
        py_path = path / "strategy.py"
        if not py_path.is_file():
            raise TemplateLoaderError(
                f"strategy.py missing: {py_path}",
                context={"template_path": str(path)},
            )

        # Unique module name per load to avoid cache collision when loading
        # multiple templates with the same filename (e.g. test reloads).
        unique_name = f"_desk_strategy_{template_name}_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(unique_name, py_path)
        if spec is None or spec.loader is None:
            raise TemplateLoaderError(
                f"Cannot create module spec for {py_path}",
                context={"file": str(py_path)},
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[unique_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as e:  # noqa: BLE001
            sys.modules.pop(unique_name, None)
            raise TemplateLoaderError(
                f"strategy.py failed to import: {e}",
                context={"file": str(py_path), "cause": str(e)},
                cause=e,
            ) from e

        # Find StrategyBase subclasses defined IN this module (not imported)
        candidates: list[type[StrategyBase]] = []
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                obj is not StrategyBase
                and issubclass(obj, StrategyBase)
                and obj.__module__ == unique_name
            ):
                candidates.append(obj)

        if len(candidates) == 0:
            raise TemplateLoaderError(
                "strategy.py defines no StrategyBase subclass",
                context={"file": str(py_path)},
            )
        if len(candidates) > 1:
            names = [c.__name__ for c in candidates]
            raise TemplateLoaderError(
                f"strategy.py defines multiple StrategyBase subclasses: {names}",
                context={"file": str(py_path), "candidates": names},
            )
        return candidates[0]

    @staticmethod
    def _validate_attribute_match(cls: type[StrategyBase], mj: ModuleJson) -> None:
        """Strategy class attributes must match module.json metadata."""
        for attr in ("name", "magic_base", "template_version"):
            if not hasattr(cls, attr):
                raise TemplateLoaderError(
                    f"Strategy class {cls.__name__} missing required attribute '{attr}'",
                    context={"class": cls.__name__, "attribute": attr},
                )
        if cls.name != mj.name:
            raise TemplateLoaderError(
                f"Strategy.name mismatch: class={cls.name!r}, module.json={mj.name!r}",
                context={"class_name": cls.name, "module_json_name": mj.name},
            )
        if cls.magic_base != mj.magic_base:
            raise TemplateLoaderError(
                f"Strategy.magic_base mismatch: class={cls.magic_base}, "
                f"module.json={mj.magic_base}",
                context={
                    "class_magic_base": cls.magic_base,
                    "module_json_magic_base": mj.magic_base,
                },
            )
        if cls.template_version != mj.template_version:
            raise TemplateLoaderError(
                f"Strategy.template_version mismatch: class={cls.template_version!r}, "
                f"module.json={mj.template_version!r}",
                context={
                    "class_version": cls.template_version,
                    "module_json_version": mj.template_version,
                },
            )

    # ---------- DB registration ----------

    @staticmethod
    def register(
        loaded: LoadedTemplate,
        engine: Engine,
        *,
        status: Literal["draft", "ready"] = "draft",
        enabled: bool | None = None,
    ) -> Strategy:
        """Persist a loaded template into `platform.db.strategies`.

        Idempotent on (strategy_id): updates existing row if name matches.
        Magic uniqueness is enforced at DB level (UNIQUE constraint) —
        will raise IntegrityError on collision with a DIFFERENT strategy.

        `enabled=None` (the default) leaves an existing row's flag alone: re-registering
        at boot or on a folder rescan must not undo the operator's choice.
        """
        mj = loaded.module_json
        with Session(engine) as session:
            existing = session.get(Strategy, mj.name)
            if existing is not None:
                existing.magic_base = mj.magic_base
                existing.template_path = str(loaded.template_path)
                existing.template_version = mj.template_version
                existing.interface_version = mj.interface_version
                existing.status = status
                if enabled is not None:
                    existing.enabled = enabled
                session.commit()
                session.refresh(existing)
                return existing
            row = Strategy(
                strategy_id=mj.name,
                name=mj.name,
                magic_base=mj.magic_base,
                template_path=str(loaded.template_path),
                template_version=mj.template_version,
                interface_version=mj.interface_version,
                status=status,
                enabled=bool(enabled),
                registered_at=datetime.now(tz=UTC),
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return row
