"""state_io atomic write + restore cascade tests."""

from __future__ import annotations

import json
from pathlib import Path

from modules.strategy_harness import load_state_with_fallback, save_state_atomic


class TestAtomicSave:
    def test_save_and_read_back(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        save_state_atomic({"x": 1, "y": "two"}, p)
        assert p.is_file()
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data == {"x": 1, "y": "two"}

    def test_second_save_writes_prev(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        prev = tmp_path / "state.prev.json"
        save_state_atomic({"v": 1}, p)
        assert not prev.is_file()  # no prev yet
        save_state_atomic({"v": 2}, p)
        assert prev.is_file()
        assert json.loads(prev.read_text())["v"] == 1
        assert json.loads(p.read_text())["v"] == 2

    def test_no_tmp_files_left_behind(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        save_state_atomic({"v": 1}, p)
        save_state_atomic({"v": 2}, p)
        # No stale .tmp files
        leftovers = [f for f in tmp_path.iterdir() if f.name.endswith(".tmp")]
        assert leftovers == []

    def test_creates_parent_dir(self, tmp_path: Path) -> None:
        p = tmp_path / "nested" / "deep" / "state.json"
        save_state_atomic({"v": 1}, p)
        assert p.is_file()


class TestRestoreCascade:
    def test_returns_none_when_nothing_exists(self, tmp_path: Path) -> None:
        assert load_state_with_fallback(tmp_path / "state.json") is None

    def test_reads_main_when_valid(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        save_state_atomic({"a": 1}, p)
        out = load_state_with_fallback(p)
        assert out == {"a": 1}

    def test_falls_to_prev_when_main_corrupt(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        prev = tmp_path / "state.prev.json"
        save_state_atomic({"v": 1}, p)
        save_state_atomic({"v": 2}, p)
        # Corrupt main
        p.write_text("{not valid", encoding="utf-8")
        out = load_state_with_fallback(p)
        assert out == {"v": 1}
        assert prev.is_file()  # untouched

    def test_falls_to_prev_when_main_missing(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        save_state_atomic({"v": 1}, p)
        save_state_atomic({"v": 2}, p)
        p.unlink()
        out = load_state_with_fallback(p)
        assert out == {"v": 1}

    def test_returns_none_when_both_corrupt(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        prev = tmp_path / "state.prev.json"
        p.write_text("garbage", encoding="utf-8")
        prev.write_text("more garbage", encoding="utf-8")
        assert load_state_with_fallback(p) is None

    def test_rejects_non_object_root(self, tmp_path: Path) -> None:
        p = tmp_path / "state.json"
        p.write_text("[1, 2, 3]", encoding="utf-8")
        assert load_state_with_fallback(p) is None
