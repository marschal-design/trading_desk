"""A rejected template must never just disappear.

Two layers: the scan aggregates every folder into loaded-or-explained (with a fake
loader, so the assertion is about the logic and not about which example happens to be
broken today), and the real strategies folder must satisfy the invariant that nothing
is silently skipped.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from modules.strategy_harness.bundled import (
    TemplateProblem,
    scan_templates,
    template_folders,
)
from modules.strategy_harness.loader import TemplateLoaderError


class _FakeLoader:
    """Loads `good` and rejects everything else with a schema-style error."""

    def __init__(self, good: str) -> None:
        self.good = good

    def load(self, folder: Path):  # noqa: ANN201 — duck-typed LoadedTemplate
        if folder.name == self.good:
            return SimpleNamespace(
                module_json=SimpleNamespace(name="good-strategy"), template_path=folder
            )
        raise TemplateLoaderError(
            "default_config.json schema invalid: 1 errors",
            context={
                "errors": [
                    {
                        "type": "extra_forbidden",
                        "loc": ("regime_filter",),
                        "msg": "Extra inputs are not permitted",
                    }
                ]
            },
        )


def _make_folders(root: Path, *names: str) -> None:
    for name in names:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "module.json").write_text("{}", encoding="utf-8")


def test_a_broken_template_is_reported_next_to_the_good_ones(tmp_path: Path) -> None:
    _make_folders(tmp_path, "good", "broken")

    scan = scan_templates(tmp_path, loader=_FakeLoader(good="good"))

    assert scan.ok is False
    assert list(scan.loaded) == ["good-strategy"]
    assert [problem.folder for problem in scan.problems] == ["broken"]


def test_the_reason_names_the_offending_field(tmp_path: Path) -> None:
    _make_folders(tmp_path, "broken")

    scan = scan_templates(tmp_path, loader=_FakeLoader(good="nothing"))

    problem = scan.problems[0]
    assert problem.strategy_id is None
    assert "regime_filter" in problem.reason
    assert "Extra inputs are not permitted" in problem.reason
    assert "default_config.json schema invalid" in problem.reason
    assert problem.detail  # the raw error stays available for a bug report


def test_bus_payload_shape(tmp_path: Path) -> None:
    _make_folders(tmp_path, "good", "broken")

    payload = scan_templates(tmp_path, loader=_FakeLoader(good="good")).to_dict()

    assert payload["root"] == str(tmp_path)
    assert payload["loaded"] == ["good-strategy"]
    assert set(payload["problems"][0]) == {"folder", "path", "strategy_id", "reason", "detail"}


def test_folders_without_module_json_are_not_templates(tmp_path: Path) -> None:
    (tmp_path / "_shared").mkdir()
    (tmp_path / "not-a-template").mkdir()
    _make_folders(tmp_path, "real")

    folders = template_folders(tmp_path)

    assert [folder.name for folder in folders] == ["real"]


def test_the_real_strategies_folder_has_no_silent_gaps() -> None:
    """Every discovered folder is either loaded or explained — never neither."""
    scan = scan_templates()
    folders = template_folders()

    accounted_for = len(scan.loaded) + len(scan.problems)

    assert accounted_for == len(folders), (
        f"{len(folders)} folders, {len(scan.loaded)} loaded, {len(scan.problems)} explained"
    )
    for problem in scan.problems:
        assert isinstance(problem, TemplateProblem)
        assert problem.reason.strip()
