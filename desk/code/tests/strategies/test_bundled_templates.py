"""Every bundled strategy template must load + be spawnable.

Two invariants: the published templates are present, and **no** folder in
`desk/strategies/` is silently rejected by the loader. A template that ships in the
repo and does not load is what the cockpit shows as "N templates rejected", so it is
caught here instead of by whoever installs the platform.

`long-ensemble-h4` is not part of the public set (excluded from `export_public`) but it
still lives in this folder, so it must load too — its `regime_filter` overlay is
declared through `template_extras`.
"""

from __future__ import annotations

from modules.strategy_harness.bundled import (
    load_bundled,
    scan_templates,
    strategies_root,
    template_dirs,
    template_folders,
)

PUBLISHED = {
    "setup-a-btc-reversal",
    "setup-c-xrp-range-fail",
    "v17-sol-liquidity-sweep-reversion",
    "v2-btc-simpel",
    "v2-eth-simpel",
}


def test_strategies_root_exists() -> None:
    assert strategies_root().is_dir()


def test_every_published_template_loads() -> None:
    loaded = load_bundled()
    missing = PUBLISHED - set(loaded)
    assert not missing, f"bundled templates failed to load: {sorted(missing)}"


def test_no_template_folder_is_rejected() -> None:
    scan = scan_templates()
    rejected = [f"{problem.folder}: {problem.reason}" for problem in scan.problems]
    assert not rejected, "templates a user would see as broken:\n" + "\n".join(rejected)


def test_template_dirs_point_at_real_template_folders() -> None:
    dirs = template_dirs()
    assert set(dirs) >= PUBLISHED
    for strategy_id, path in dirs.items():
        assert (path / "module.json").is_file(), f"{strategy_id} -> {path}"


def test_publishable_folders_are_discovered() -> None:
    names = {folder.name for folder in template_folders()}
    assert names >= PUBLISHED
