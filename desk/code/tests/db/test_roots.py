"""Database roots: what is on disk, and is the brain looking at the wrong one."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from db.roots import describe_roots, inspect_root, warn_if_stale_root


def _platform_with_instances(path: Path, count: int = 1) -> None:
    path.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path / "platform.db")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS instances (instance_id TEXT)")
        for index in range(count):
            conn.execute("INSERT INTO instances VALUES (?)", (f"inst-{index}",))
        conn.commit()
    finally:
        conn.close()


def test_missing_root_reports_not_present(tmp_path: Path) -> None:
    info = inspect_root("paper", "desk_run", tmp_path / "nope")
    assert info.exists is False
    assert info.has_data is False
    assert info.summary() == "not present"


def test_present_but_empty_root(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    info = inspect_root("paper", "desk_run", empty)
    assert info.exists is True
    assert info.files == {}
    assert info.summary() == "present, no databases"


def test_root_with_instances_counts_as_data(tmp_path: Path) -> None:
    root = tmp_path / "used"
    _platform_with_instances(root, count=3)

    info = inspect_root("paper", "desk_run", root)

    assert info.has_data is True
    assert info.counts["platform.instances"] == 3
    assert info.counts["platform.accounts"] == 0  # table absent → 0, not an error
    assert "instances=3" in info.summary()


def test_describe_roots_accepts_an_explicit_list(tmp_path: Path) -> None:
    root = tmp_path / "used"
    _platform_with_instances(root)
    known = [("paper", "desk_run", root), ("other", "x", tmp_path / "nope")]

    infos = describe_roots(known)

    assert [info.label for info in infos] == ["paper", "other"]
    assert infos[0].has_data is True
    assert infos[1].exists is False


def test_warn_flags_a_stale_root_when_the_active_one_is_empty(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    old = tmp_path / "old"
    _platform_with_instances(old, count=2)
    new = tmp_path / "new"
    new.mkdir()
    known = [("paper pilot", "desk_run", old), ("operator", "operator", new)]

    with caplog.at_level("WARNING"):
        flagged = warn_if_stale_root(new, known)

    assert [info.path for info in flagged] == [old]
    assert "has data" in caplog.text
    assert "DESK_DB_ROOT" in caplog.text


def test_no_warning_when_the_active_root_already_has_data(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    old = tmp_path / "old"
    _platform_with_instances(old)
    active = tmp_path / "active"
    _platform_with_instances(active)
    known = [("paper pilot", "desk_run", old), ("operator", "operator", active)]

    with caplog.at_level("WARNING"):
        flagged = warn_if_stale_root(active, known)

    assert flagged == []
    assert "has data" not in caplog.text
