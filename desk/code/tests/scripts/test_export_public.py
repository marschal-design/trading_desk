"""export_public builds the curated public tree (and refuses to ship junk)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.export_public import REQUIRED_FILES, ExportError, build_snapshot, main

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

REQUIRED = REQUIRED_FILES


def _write(path: Path, text: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "private"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    for name in REQUIRED:
        _write(repo / name, "# required\n")
    _write(repo / ".gitignore", ".env\nnode_modules/\n*.db\n")
    _write(repo / "desk/strategies/v2-btc-simpel/config.yaml")
    _write(repo / "desk/compliance/ftmo_rules.json")
    _write(repo / "research/old_run/INDEX.md")
    _write(repo / "research/second_run/README.md")
    _write(repo / "desk/strategies/long-ensemble-h4/config.yaml")
    _write(repo / "node_modules/pkg/index.js")
    _write(repo / ".env", "SECRET=1\n")
    _write(repo / "desk/code/data/platform.db", "binary\n")
    # One file that is genuinely tracked, so the --cached path is exercised.
    _write(repo / "desk/code/bus/rpc.py")
    subprocess.run(
        ["git", "-C", str(repo), "add", "desk/code/bus/rpc.py"], check=True, capture_output=True
    )
    # Tracked even though its suffix is blocked: --force-added on purpose.
    _write(repo / "desk/code/legacy.db", "binary\n")
    subprocess.run(
        ["git", "-C", str(repo), "add", "-f", "desk/code/legacy.db"],
        check=True,
        capture_output=True,
    )
    return repo


def test_snapshot_copies_sources_and_drops_private_paths(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"

    assert main(["--repo-root", str(repo), "--dest", str(dest)]) == 0

    assert (dest / "desk/strategies/v2-btc-simpel/config.yaml").is_file()
    assert (dest / "desk/compliance/ftmo_rules.json").is_file()
    assert (dest / "desk/code/bus/rpc.py").is_file()
    for required in REQUIRED:
        assert (dest / required).is_file(), required
    assert not (dest / "research/old_run").exists()
    assert not (dest / "research/second_run").exists()
    assert not (dest / "desk/strategies/long-ensemble-h4").exists()
    assert not (dest / "node_modules").exists()
    assert not (dest / ".env").exists()
    assert not (dest / ".git").exists()


def test_blocked_suffix_is_skipped_even_when_tracked(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"

    snapshot = build_snapshot(repo, dest)

    assert "desk/code/legacy.db" in snapshot.skipped
    assert not (dest / "desk/code/legacy.db").exists()


def test_extra_exclude_prefix(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"

    assert (
        main(["--repo-root", str(repo), "--dest", str(dest), "--exclude", "desk/compliance"]) == 0
    )

    assert not (dest / "desk/compliance").exists()
    assert (dest / "desk/strategies/v2-btc-simpel/config.yaml").is_file()


def test_missing_required_file_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "LICENSE").unlink()

    with pytest.raises(ExportError, match="LICENSE"):
        build_snapshot(repo, tmp_path / "public")


def test_non_empty_destination_is_refused_then_cleared_with_force(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"
    _write(dest / "stale/leftover.md")

    assert main(["--repo-root", str(repo), "--dest", str(dest)]) == 1
    assert (dest / "stale/leftover.md").is_file()

    assert main(["--repo-root", str(repo), "--dest", str(dest), "--force"]) == 0
    assert not (dest / "stale").exists()
    assert (dest / "README.md").is_file()


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"

    assert main(["--repo-root", str(repo), "--dry-run"]) == 0
    assert not dest.exists()


def test_manifest_lists_copied_and_excluded(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    dest = tmp_path / "public"
    manifest = tmp_path / "manifest.txt"

    assert main(["--repo-root", str(repo), "--dest", str(dest), "--manifest", str(manifest)]) == 0

    text = manifest.read_text(encoding="utf-8")
    assert "copied README.md" in text
    assert "excluded research/second_run/README.md" in text
    assert "excluded desk/strategies/long-ensemble-h4/config.yaml" in text


class TestVerifySnapshot:
    """The exporter is the last gate before a public push."""

    def test_a_clean_snapshot_passes(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "README.md", "# ok\n")
        _write(dest / "desk/code/module.py", "x = 1\n")

        stats = verify_snapshot(dest)
        assert stats["files"] == 2

    def test_a_machine_path_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "notes.md", "see C:" + "\\" + "Users" + "\\" + "someone" + "\\" + "desk\n")

        with pytest.raises(ExportError, match="machine path"):
            verify_snapshot(dest)

    def test_a_placeholder_is_documentation_not_a_leak(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "notes.md", "set C:" + "\\" + "Users" + "\\" + "<user>" + "\\" + "desk\n")

        assert verify_snapshot(dest)["files"] == 1

    def test_a_raw_drive_path_in_prose_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "notes.md", "the terminal lives in D:" + "\\" + "My Terms" + "\\" + "1\n")

        with pytest.raises(ExportError, match="machine path"):
            verify_snapshot(dest)

    def test_a_drive_path_in_data_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "run.json", '{"data_file": "D:' + "\\\\" + "data" + "\\\\" + 'x.csv"}\n')

        with pytest.raises(ExportError, match="machine path"):
            verify_snapshot(dest)

    def test_a_drive_path_with_a_late_placeholder_still_fails(self, tmp_path: Path) -> None:
        """A placeholder further along must not launder the path it sits in."""
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "notes.md", "D:/Code/proj/instances/<name>/state.json\n")

        with pytest.raises(ExportError, match="machine path"):
            verify_snapshot(dest)

    def test_a_placeholder_in_the_third_segment_is_allowed(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(
            dest / "notes.md", "clones into C:" + "\\" + "Users" + "\\" + "<user>" + "\\" + "desk\n"
        )

        assert verify_snapshot(dest)["files"] == 1

    def test_a_drive_path_in_code_is_not_flagged(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "test_paths.py", 'BAD = "D:' + "\\\\" + 'nowhere"  # a fixture\n')

        assert verify_snapshot(dest)["files"] == 1

    def test_a_tool_cache_created_in_the_snapshot_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "desk/code/.ruff_cache/123", "cached")
        with pytest.raises(ExportError, match="blocked directory"):
            verify_snapshot(dest)

    def test_a_runtime_file_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "desk/code/desk-data/platform.db", "binary")
        with pytest.raises(ExportError, match="blocked file"):
            verify_snapshot(dest)

    def test_the_snapshot_carries_the_public_marker(self, tmp_path: Path) -> None:
        from scripts.export_public import PUBLIC_SNAPSHOT_MARKER

        repo = _make_repo(tmp_path)
        dest = tmp_path / "snap"
        build_snapshot(repo, dest)

        assert (dest / PUBLIC_SNAPSHOT_MARKER).is_file()

    def test_a_dead_relative_link_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "README.md", "see [the runbook](desk/documentation/RUNBOOK.md)\n")

        with pytest.raises(ExportError, match="dead link"):
            verify_snapshot(dest)

    def test_a_link_to_a_missing_parent_file_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "docs/how.md", "see [notes](../private/notes.md)\n")

        with pytest.raises(ExportError, match="dead link"):
            verify_snapshot(dest)

    def test_an_absolute_link_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "docs/how.md", "see [x](/desk/code/docs/BUS_TOPICS.md)\n")

        with pytest.raises(ExportError, match="absolute link"):
            verify_snapshot(dest)

    def test_resolvable_links_pass(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "docs/README.md", "[how](how.md) · [top](../README.md)\n")
        _write(dest / "docs/how.md", "# how\n")
        _write(dest / "README.md", "# readme\n")

        assert verify_snapshot(dest)["links"] == 2

    def test_a_dead_same_file_anchor_fails(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "README.md", "# Safety first\n\nsee [safety](#safety)\n")

        with pytest.raises(ExportError, match="dead anchor"):
            verify_snapshot(dest)

    def test_a_live_anchor_passes(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(
            dest / "README.md",
            "## The safety model (read this)\n\n[go](#the-safety-model-read-this)\n",
        )

        assert verify_snapshot(dest)["links"] == 1

    def test_external_links_and_code_blocks_are_not_links(self, tmp_path: Path) -> None:
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(
            dest / "README.md",
            "[site](https://example.com/x) · [mail](mailto:a@b.c)\n"
            "\n```powershell\nStart-Process [npm](nope.md)\n```\n",
        )

        assert verify_snapshot(dest)["links"] == 0

    def test_a_local_exclude_file_keeps_personal_paths_out(self, tmp_path: Path) -> None:
        from scripts.export_public import LOCAL_EXCLUDES_FILE

        repo = _make_repo(tmp_path)
        _write(repo / "desk/strategies/my-private/config.yaml")
        # A comment and a bare prefix: the file is edited by hand, so both are normal.
        _write(repo / LOCAL_EXCLUDES_FILE, "# my own strategies\ndesk/strategies/my-private\n")
        dest = tmp_path / "snap"

        build_snapshot(repo, dest)

        assert not (dest / "desk/strategies/my-private").exists()
        assert (dest / "desk/strategies/v2-btc-simpel/config.yaml").is_file()


class TestReleases:
    """Publishing again is a commit on top of the snapshot, never a rewrite."""

    def _published(self, tmp_path: Path) -> tuple[Path, Path]:
        from scripts.export_public import init_repository

        repo = _make_repo(tmp_path)
        dest = tmp_path / "snap"
        build_snapshot(repo, dest)
        init_repository(dest, "first")
        return repo, dest

    def _commits(self, dest: Path) -> int:
        out = subprocess.run(
            ["git", "-C", str(dest), "rev-list", "--count", "HEAD"],
            capture_output=True,
            check=True,
        )
        return int(out.stdout.decode().strip())

    def test_a_release_adds_a_commit_and_keeps_the_remote(self, tmp_path: Path) -> None:
        from scripts.export_public import commit_snapshot

        repo, dest = self._published(tmp_path)
        subprocess.run(
            ["git", "-C", str(dest), "remote", "add", "origin", "https://example.invalid/x.git"],
            check=True,
            capture_output=True,
        )
        _write(repo / "CHANGELOG.md", "# changed\n")

        build_snapshot(repo, dest, keep_git=True)
        assert commit_snapshot(dest, "second") is True

        assert self._commits(dest) == 2
        remotes = subprocess.run(
            ["git", "-C", str(dest), "remote"], capture_output=True, check=True
        )
        assert "origin" in remotes.stdout.decode()
        assert (dest / "CHANGELOG.md").read_text(encoding="utf-8") == "# changed\n"

    def test_a_release_drops_files_that_left_the_source(self, tmp_path: Path) -> None:
        from scripts.export_public import commit_snapshot

        repo, dest = self._published(tmp_path)
        assert (dest / "desk/compliance/ftmo_rules.json").is_file()
        (repo / "desk/compliance/ftmo_rules.json").unlink()

        build_snapshot(repo, dest, keep_git=True)
        commit_snapshot(dest, "remove")

        assert not (dest / "desk/compliance").exists()

    def test_a_nested_git_directory_still_fails(self, tmp_path: Path) -> None:
        """Only the snapshot's own `.git` is allowed — a copied one is a leak."""
        from scripts.export_public import verify_snapshot

        dest = tmp_path / "snap"
        _write(dest / "desk/code/.git/config", "[core]\n")

        with pytest.raises(ExportError, match="blocked directory"):
            verify_snapshot(dest)

    def test_an_unchanged_tree_makes_no_commit(self, tmp_path: Path) -> None:
        from scripts.export_public import commit_snapshot

        _repo, dest = self._published(tmp_path)

        build_snapshot(_repo, dest, keep_git=True)
        assert commit_snapshot(dest, "no-op") is False
        assert self._commits(dest) == 1

    def test_commit_without_a_snapshot_repository_is_refused(self, tmp_path: Path) -> None:
        repo = _make_repo(tmp_path)

        with pytest.raises(ExportError, match="--init-git"):
            build_snapshot(repo, tmp_path / "fresh", keep_git=True)
