"""deployment — desired-state manifest + reconcile (Phase 8f).

The manifest is the git-tracked source of truth for WHICH strategy instances
should run on WHICH accounts with WHICH bucket-B overrides. The reconciler
diffs the manifest against actual platform state and spawns/despawns to match;
it doubles as the boot-time rehydration path (Phase 8f.3).

Exports:
  DeploymentManifest   — validated Pydantic model of the manifest file
  ManifestAccount      — one account row to ensure in platform.db
  ManifestInstance     — one desired instance (strategy + account + run_tag + overrides)
  ManifestError        — raised on parse / schema / internal-consistency failure
  load_manifest        — read + validate a manifest.json from disk
"""

from .manifest import (
    DeploymentManifest,
    ManifestAccount,
    ManifestError,
    ManifestInstance,
    load_manifest,
)
from .reconcile import (
    DesiredInstance,
    ReconcileError,
    ReconcileResult,
    reconcile,
)

__all__ = [
    "DeploymentManifest",
    "DesiredInstance",
    "ManifestAccount",
    "ManifestError",
    "ManifestInstance",
    "ReconcileError",
    "ReconcileResult",
    "load_manifest",
    "reconcile",
]
