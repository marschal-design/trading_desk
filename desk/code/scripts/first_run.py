"""first_run — make the bundled strategies visible + spawnable on a fresh install.

The cockpit's Strategy Manager reads `platform.db.strategies`; a fresh clone has no
rows, so the tab looks broken even though the platform works. This command registers
every valid template from `desk/strategies/` into the DB of the brain you will run.

Usage (from desk/code):
    python -m scripts.first_run                      # paper pilot (desk_run)
    python -m scripts.first_run --brain operator     # operator brain
    python -m scripts.first_run --db-root D:\\desk\\dbs

Exit codes: 0 = registered, 1 = nothing registered (no valid templates).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_DESK_ROOT = Path(__file__).resolve().parents[2]  # desk/ (parent of desk/code/)
if str(_DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(_DESK_ROOT))

from db.engines import (  # noqa: E402
    make_prod_engines,
    operator_db_root,
    run_db_root,
)
from modules.strategy_harness.bundled import (  # noqa: E402
    ensure_paper_account,
    ensure_registered,
    scan_templates,
    strategies_root,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts.first_run",
        description="Register the bundled strategy templates into a brain's platform.db.",
    )
    parser.add_argument(
        "--brain",
        choices=("desk_run", "operator"),
        default="desk_run",
        help="Which brain's DB root to target (default: desk_run).",
    )
    parser.add_argument(
        "--db-root",
        type=Path,
        help="Explicit DB root (overrides --brain).",
    )
    parser.add_argument(
        "--strategies-root",
        type=Path,
        help="Folder with bundled templates (default: desk/strategies).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    db_root = args.db_root or (operator_db_root() if args.brain == "operator" else run_db_root())
    path = args.strategies_root or strategies_root()
    if not path.is_dir():
        print(f"ERROR: strategies folder not found: {path}", file=sys.stderr)
        return 1

    engines = make_prod_engines(db_root)
    try:
        account = ensure_paper_account(engines.platform)
        registered = ensure_registered(engines.platform, path)
    finally:
        engines.dispose_all()

    if not registered:
        print(f"ERROR: no valid templates found in {path}", file=sys.stderr)
        return 1

    print(f"[OK] {len(registered)} bundled strategies registered in {db_root / 'platform.db'}")
    for strategy_id in registered:
        print(f"  - {strategy_id}")
    print(f"[OK] paper account ready: {account}")

    # A rejected template is the difference between "it works" and "my strategy is
    # ignored"; say it here too, not only in the log.
    problems = scan_templates(path).problems
    if problems:
        print(f"\n[!] {len(problems)} template(s) rejected:")
        for problem in problems:
            print(f"  - {problem.folder}: {problem.reason}")

    print(
        "\nThe Strategy Manager tab now lists them. Spawning also works because the "
        "brain loads the same folder as template_dirs."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
