"""desk-cli register-template — strategy template CI gate (Phase 7L V3).

Validates + tests a strategy template folder, then registers it into
`platform.db.strategies` with status="ready" if all checks pass.

Pipeline (matches STRATEGY_TEMPLATE_GUIDE.md §5.6):
  1. Load template via TemplateLoader (validates module.json schema,
     default_config.json schema, shared_library_deps versions, strategy
     class attributes match module.json)
  2. Run pytest on the template's tests/ subdir
  3. On success: TemplateLoader.register(..., status="ready")
  4. On any failure: report + register with status="draft" + exit 1

Usage:
  python -m scripts.register_template \\
      --template desk/strategies/sol-liquidity-sweep-reversion \\
      --db desk/instances/platform.db

  # Or via the (planned) desk-cli wrapper:
  desk-cli register-template sol-liquidity-sweep-reversion

Exit codes:
  0 — template registered with status="ready"
  1 — template loaded but tests failed; registered as "draft"
  2 — template load itself failed (schema, missing files, etc.)
  3 — unrecoverable error (DB connection, etc.)
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from pathlib import Path

# Phase 7k.5: templates that declare `shared_library_deps` import from
# `strategies._shared.*` at module load time. The TemplateLoader does a raw
# `importlib.util.spec_from_file_location` + `exec_module`, so the `strategies`
# package must already be on sys.path when this script runs. Pyproject pytest
# config adds `..` for the test path, but standalone `-m scripts.X` invocation
# doesn't; we inject it here so templates load identically regardless of caller.
_DESK_ROOT = Path(__file__).resolve().parents[2]  # desk/ (parent of desk/code/)
if str(_DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(_DESK_ROOT))

from sqlalchemy import create_engine  # noqa: E402

from modules.strategy_harness import TemplateLoader, TemplateLoaderError  # noqa: E402

_log = logging.getLogger(__name__)


def _load_template(template_path: Path):
    """Returns LoadedTemplate or None on failure (with reason logged)."""
    if not template_path.is_dir():
        print(f"ERROR: template path is not a directory: {template_path}", file=sys.stderr)
        return None
    try:
        loaded = TemplateLoader().load(template_path)
        print(
            f"[OK] Template loaded: {loaded.module_json.name} v{loaded.module_json.template_version}"
        )
        return loaded
    except TemplateLoaderError as e:
        print(f"ERROR: TemplateLoader rejected the template:\n  {e}", file=sys.stderr)
        return None
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: unexpected load failure: {e}", file=sys.stderr)
        return None


def _run_tests(template_path: Path, pytest_args: list[str] | None = None) -> bool:
    """Run pytest on template's tests/ subdir. Returns True iff all pass."""
    tests_dir = template_path / "tests"
    if not tests_dir.is_dir():
        print(
            f"WARNING: template has no tests/ subdir at {tests_dir} — "
            "skipping pytest step (strategy is not ship-ready without tests)",
            file=sys.stderr,
        )
        return False  # missing tests = not ready
    cmd = [sys.executable, "-m", "pytest", str(tests_dir), "-q"]
    if pytest_args:
        cmd.extend(pytest_args)
    print(f"\n--- Running: {' '.join(cmd)} ---")
    result = subprocess.run(cmd, check=False)
    if result.returncode == 0:
        print("[OK] All tests passed")
        return True
    print(f"[FAIL] pytest exit code {result.returncode}", file=sys.stderr)
    return False


def _register(loaded, db_path: Path, *, status: str) -> int:
    """Persist into platform.db.strategies. Returns 0 on success."""
    try:
        engine = create_engine(f"sqlite:///{db_path.resolve()}", future=True)
        # Ensure table exists — for production deploys the DB should already
        # be migrated; we create_all() here to keep the CLI self-contained
        # for dev / CI ephemeral DBs.
        from db.base import PlatformBase

        PlatformBase.metadata.create_all(engine)
        row = TemplateLoader.register(loaded, engine, status=status, enabled=False)
        print(
            f"\n[OK] Registered '{row.strategy_id}' with status='{row.status}' "
            f"(magic_base={row.magic_base}, template_version={row.template_version}, "
            f"interface_version={row.interface_version})"
        )
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: DB registration failed: {e}", file=sys.stderr)
        return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts.register_template",
        description=(
            "Validate + test + register a desk-platform strategy template. "
            "Implements the CI gate from STRATEGY_TEMPLATE_GUIDE §5.6."
        ),
    )
    parser.add_argument(
        "--template",
        type=Path,
        required=True,
        help="Path to strategy template directory (contains strategy.py).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("desk/instances/platform.db"),
        help="Path to platform.db (default: desk/instances/platform.db).",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip pytest step (registers with status='draft' instead of 'ready'). "
        "Use ONLY for non-ship development iteration.",
    )
    parser.add_argument(
        "--pytest-args",
        nargs=argparse.REMAINDER,
        help="Extra args forwarded to pytest (e.g. -k name -v).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    # 1. Load template
    loaded = _load_template(args.template)
    if loaded is None:
        return 2

    # 2. Run tests (optional skip)
    if args.skip_tests:
        print("⚠  --skip-tests set; registering as 'draft'")
        return _register(loaded, args.db, status="draft")

    tests_passed = _run_tests(args.template, args.pytest_args)
    if not tests_passed:
        print(
            "\n⚠  Tests failed/missing → registering as 'draft' (not ship-ready)", file=sys.stderr
        )
        _register(loaded, args.db, status="draft")
        return 1

    # 3. Register as ready
    return _register(loaded, args.db, status="ready")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
