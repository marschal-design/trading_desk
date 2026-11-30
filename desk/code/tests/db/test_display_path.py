"""`display_path`: a path as a user (and a screenshot) should see it."""

from __future__ import annotations

from pathlib import Path

from db.engines import PROJECT_ROOT, display_path


def test_a_path_inside_the_checkout_becomes_relative() -> None:
    shown = display_path(PROJECT_ROOT / "desk" / "strategies")

    assert shown == "desk/strategies"
    assert ":" not in shown  # no drive letter, so no machine in the string


def test_an_absolute_path_the_user_chose_keeps_its_form(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere" / "strategies"

    assert display_path(outside) == str(outside.resolve())


def test_a_string_is_accepted() -> None:
    assert display_path(str(PROJECT_ROOT / "docs")) == "docs"
