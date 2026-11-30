"""Build a publishable snapshot of the repository.

The public release is a curated subset. A few paths carry work that stays private,
and the private git history contains material that was removed later (so publishing
that history would leak it). This script assembles a clean tree instead: tracked and
new-but-not-ignored files, minus the excluded paths, with no ``.git`` and no runtime
state. The result can be pushed as a single initial commit.

Usage (from anywhere)::

    python desk/code/scripts/export_public.py --dest ..\\trading_desk --init-git
"""

from __future__ import annotations

import argparse
import contextlib
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Paths that stay in the private repository (prefix match, "/"-separated).
DEFAULT_EXCLUDE_PREFIXES: tuple[str, ...] = (
    "research/old_run",  # legacy studies with hardcoded paths into a machine that is gone
    "research/second_run",  # V4 research engine — private
    # The real deployments name actual broker accounts and the operator's risk settings.
    # `manifest.example.json` ships instead; these two stay private.
    "desk/deployment/manifest.json",
    "desk/deployment/operator.json",
    "desk/strategies/long-ensemble-h4",  # private strategy
    # The public set has two worked examples (v2-btc-simpel, v17-sol-liquidity-sweep-reversion).
    # These three are research ports whose docs still point at the private pipeline.
    "desk/strategies/setup-a-btc-reversal",
    "desk/strategies/setup-c-xrp-range-fail",
    "desk/strategies/v2-eth-simpel",
    "desk/documentation",  # handoffs, audits, status: the public docs live in docs/
    # Dependabot has to run where the code changes are made, not on the mirror: a PR
    # merged into a snapshot is overwritten by the next export. Kept private on purpose.
    ".github/dependabot.yml",
    "desk/_archive",  # finished phase plans and audits: history, not guidance
    "desk/design",  # pre-redesign mockups; the cockpit's own screenshots replace them
    # Reconciliation scripts compare against the private research baseline; they cannot
    # run in a public checkout, so the published numbers stand on their own.
    "desk/strategies/v2-btc-simpel/_reconcile.py",
    "desk/strategies/v2-btc-simpel/_reconcile_v10.py",
    "desk/code/docs/MODULES.md",  # internal module spec (ARCHITECTURE.md is public)
    "desk/code/docs/LOGDESIGN.md",  # internal log/retention spec (DATABASE.md is public)
)

# Files a public snapshot must contain before it is worth pushing.
REQUIRED_FILES: tuple[str, ...] = (
    "README.md",
    "LICENSE",
    "NOTICE",
    "SECURITY.md",
    "CONTRIBUTING.md",
    ".gitignore",
    "desk.cmd",
    "setup.cmd",
    "docs/README.md",
    "docs/explanation.md",
)

# Personal paths (a machine-specific strategy, a local scratch folder) are not a
# property of the project, so they come from a gitignored local file instead of a
# constant in this script.
LOCAL_EXCLUDES_FILE = ".public-excludes"

# Defence in depth: never copy these even if they are somehow tracked.
BLOCKED_NAMES: frozenset[str] = frozenset(
    {"credentials.db", "desk.db", ".env", "state.json", "state.prev.json", "crisis.lock"}
)
BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".db",
    ".db-shm",
    ".db-wal",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
)
BLOCKED_DIR_PARTS: tuple[str, ...] = (
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".claude_cache",
    "vendors",
)


class ExportError(RuntimeError):
    """The snapshot cannot be built as asked."""


# Present only in the published snapshot; the CI format gate keys off it.
PUBLIC_SNAPSHOT_MARKER = ".public-snapshot"

# A machine path in a published file (a Windows user profile, a POSIX home) is either a
# leaked personal detail or a broken instruction. `verify_snapshot` refuses it; a
# `<user>`-style placeholder is documentation and stays allowed.
_MACHINE_PATH = re.compile(
    r"[A-Za-z]:[\\/]Users[\\/](?!<)[^\\/\s`\"']+|/home/(?!<)[a-z0-9._-]+/",
    re.IGNORECASE,
)
# Prose and data files must not carry a raw drive-letter path at all: it either names
# someone's machine or points at a folder the reader does not have. Code may (a test
# fixture), so this only runs on `.md` and `.json`.
_DOC_DRIVE_PATH = re.compile(r"(?<![A-Za-z<])[A-Za-z]:[\\/]+")
_TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".json",
        ".toml",
        ".yml",
        ".yaml",
        ".ps1",
        ".cmd",
        ".bat",
        ".txt",
        ".cfg",
        ".ini",
        ".css",
    }
)

# `[text](target)` / `![alt](target "title")` — enough for the links these docs write.
_MD_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_EXTERNAL_LINK_PREFIXES = ("http://", "https://", "mailto:", "tel:")
_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass
class Snapshot:
    dest: Path
    copied: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    prefixes: tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum((self.dest / rel).stat().st_size for rel in self.copied)


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def read_local_excludes(path: Path) -> tuple[str, ...]:
    """Path prefixes from a gitignored local file: one per line, `#` comments allowed."""
    if not path.is_file():
        return ()
    prefixes: list[str] = []
    # utf-8-sig: an editor on Windows may write a BOM, which would otherwise become
    # part of the first prefix and print as garbage.
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        entry = line.split("#", 1)[0].strip().lstrip("\ufeff").strip()
        if entry:
            prefixes.append(_norm(entry).strip("/"))
    return tuple(prefixes)


def _under_any(rel: str, prefixes: tuple[str, ...]) -> bool:
    return any(rel == prefix or rel.startswith(prefix + "/") for prefix in prefixes)


def _blocked(rel: str) -> bool:
    parts = rel.split("/")
    if any(part.lower() in BLOCKED_DIR_PARTS for part in parts[:-1]):
        return True
    name = parts[-1].lower()  # case-insensitive: a Windows FS is (audit H8)
    if name in BLOCKED_NAMES:
        return True
    if name.startswith(".env") and name not in (
        ".env.example",
        ".env.sample",
        ".env.template",
    ):
        return True  # .env, .env.local, .env.production … (keep the templates)
    return any(name.endswith(suffix) for suffix in BLOCKED_SUFFIXES)


def list_candidate_files(repo_root: Path) -> list[str]:
    """Tracked files plus untracked-but-not-ignored files, as "/"-separated paths."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ExportError(
            f"git ls-files failed in {repo_root}: {result.stderr.decode('utf-8', 'replace').strip()}"
        )
    entries = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    return sorted({_norm(entry) for entry in entries if entry})


def _purge(dest: Path, *, keep_git: bool = False) -> None:
    """Empty `dest` so a rebuild starts clean.

    A previous snapshot contains a `.git` directory, and git marks its objects read-only;
    `rmtree` then fails with PermissionError on Windows. Clear the bit first — otherwise
    the second publication of a repository is impossible without manual cleanup.

    `keep_git` keeps the repository itself (history, remote, branch) and empties everything
    else, which is what a *release* does: build the new tree, commit it on top of the old
    one, so the public repository accumulates history instead of being rewritten.
    """
    for path in dest.rglob("*"):
        if keep_git and (".git" in path.relative_to(dest).parts):
            continue
        if path.is_file():
            with contextlib.suppress(OSError):
                path.chmod(stat.S_IWRITE | stat.S_IREAD)
    for entry in dest.iterdir():
        if keep_git and entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def build_snapshot(
    repo_root: Path,
    dest: Path,
    excludes: tuple[str, ...] = (),
    force: bool = False,
    exclude_from: Path | None = None,
    keep_git: bool = False,
) -> Snapshot:
    repo_root = repo_root.resolve()
    dest = dest.resolve()
    if not (repo_root / ".git").exists():
        raise ExportError(f"{repo_root} is not a git repository")
    if keep_git and not (dest / ".git").exists():
        raise ExportError(
            f"--commit needs an existing snapshot repository at {dest}; "
            "use --init-git for the first publication"
        )

    # Never let a typo turn the exporter into a deleter (audit H8): `--dest .`
    # would rmtree the working tree, `--dest ..` the parent directory.
    if (
        dest == repo_root
        or repo_root in dest.parents
        or dest in repo_root.parents
        or dest == Path(dest.anchor)
    ):
        raise ExportError(
            f"refusing to use {dest} as the snapshot destination — it overlaps the "
            f"repository at {repo_root}; pick an empty directory outside it"
        )

    if keep_git:
        _purge(dest, keep_git=True)
    elif dest.exists() and any(dest.iterdir()):
        if not force:
            raise ExportError(f"destination {dest} exists and is not empty (use --force)")
        _purge(dest)

    prefixes = (
        DEFAULT_EXCLUDE_PREFIXES
        + read_local_excludes(
            exclude_from if exclude_from is not None else repo_root / LOCAL_EXCLUDES_FILE
        )
        + tuple(_norm(item).strip("/") for item in excludes)
    )
    snapshot = Snapshot(dest=dest, prefixes=prefixes)
    for rel in list_candidate_files(repo_root):
        source = repo_root / rel
        if _under_any(rel, prefixes):
            snapshot.excluded.append(rel)
            continue
        if _blocked(rel) or not source.is_file():
            snapshot.skipped.append(rel)
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        snapshot.copied.append(rel)

    missing = [name for name in REQUIRED_FILES if not (dest / name).is_file()]
    if missing:
        raise ExportError(
            "snapshot is missing required files: " + ", ".join(missing) + " (nothing was pushed)"
        )
    # Marker the CI reads: the public snapshot is ruff-format clean, the private
    # working tree is not (yet), so the format gate only applies where it can pass.
    (dest / PUBLIC_SNAPSHOT_MARKER).write_text(
        "This tree is a published snapshot built by desk/code/scripts/export_public.py.\n"
        "It is ruff-format clean, and CI enforces that here. Do not copy this marker\n"
        "back into a working repository.\n",
        encoding="utf-8",
        newline="\n",
    )
    return snapshot


def _relative_links(text: str) -> list[str]:
    """Link targets in a Markdown file, minus the ones that cannot dangle.

    Fenced code blocks are skipped: they hold shell commands and diagrams, not links.
    A bare `#anchor` stays in the list, because a heading can be renamed.
    """
    targets: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for target in _MD_LINK.findall(line):
            if target.lower().startswith(_EXTERNAL_LINK_PREFIXES):
                continue
            targets.append(target)
    return targets


def _slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation, spaces to dashes."""
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s+", "-", text)


def _anchors(path: Path) -> set[str]:
    """Every heading anchor in a Markdown file (fenced code blocks excluded)."""
    found: set[str] = set()
    in_fence = False
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return found
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^#{1,6}\s+(.*)$", line)
        if match:
            found.add(_slug(match.group(1)))
    return found


def _check_links(dest: Path, rel: str, text: str, problems: list[str]) -> None:
    """Every relative link and every `#anchor` must resolve inside the snapshot."""
    source_dir = (dest / rel).parent
    for target in _relative_links(text):
        path_part = target.split("#", 1)[0].split("?", 1)[0]
        fragment = target.split("#", 1)[1] if "#" in target else ""
        if path_part.startswith(("/", "\\")) or _DRIVE_PATH.match(path_part):
            problems.append(f"absolute link {target!r} in {rel}")
            continue
        resolved = source_dir / (path_part or (dest / rel).name)
        try:
            resolved.relative_to(dest)
        except ValueError:
            problems.append(f"link leaves the snapshot: {target!r} in {rel}")
            continue
        if not resolved.exists():
            problems.append(f"dead link {target!r} in {rel}")
            continue
        if fragment and resolved.suffix.lower() == ".md":
            anchors = _anchors(resolved)
            # GitHub de-duplicates repeated headings with a "-1", "-2", … suffix.
            if fragment not in anchors and not any(
                fragment.startswith(f"{anchor}-") and fragment[len(anchor) + 1 :].isdigit()
                for anchor in anchors
            ):
                problems.append(f"dead anchor {target!r} in {rel}")


def _placeholder_near(text: str, start: int) -> bool:
    """True when the drive path starting at `start` uses `<placeholder>` segments.

    `C:\\Users\\<user>\\desk` is documentation; `D:\\Code\\x\\instances\\<name>` is somebody's
    disk that merely mentions a placeholder later. So only the first few segments count.
    """
    separators = [m.end() for m in re.finditer(r"[\\/]", text[start : start + 80])]
    end = start + (separators[3] if len(separators) > 3 else min(80, len(text) - start))
    return "<" in text[start:end]


def verify_snapshot(dest: Path) -> dict[str, int]:
    """Refuse a snapshot that would embarrass us once it is public.

    Four classes, each found for real while preparing the first release: a cache or
    database directory that the copy step does not own (`.ruff_cache` appears when a
    tool runs *in* the snapshot), a machine-specific path in a shipped file, a runtime
    file that must never leave the machine, and a documentation link that points at a
    path the public tree does not contain. Failing here is the point: the exporter is
    the last gate before a push.
    """
    problems: list[str] = []
    stats = {"files": 0, "text": 0, "links": 0}
    for path in dest.rglob("*"):
        rel = path.relative_to(dest).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue  # the snapshot's own repository (created by --init-git/--commit)
        parts = set(rel.split("/"))
        if parts & set(BLOCKED_DIR_PARTS):
            problems.append(f"blocked directory in snapshot: {rel}")
            continue
        if not path.is_file():
            continue
        stats["files"] += 1
        if _blocked(rel):
            problems.append(f"blocked file in snapshot: {rel}")
            continue
        if path.suffix.lower() not in _TEXT_SUFFIXES:
            continue
        stats["text"] += 1
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in _MACHINE_PATH.finditer(text):
            problems.append(f"machine path {match.group(0)!r} in {rel}")
        if path.suffix.lower() in {".md", ".json"}:
            for match in _DOC_DRIVE_PATH.finditer(text):
                if _placeholder_near(text, match.start()):
                    continue
                window = text[match.start() : match.start() + 40].split()[0]
                problems.append(f"machine path {window!r} in {rel}")
        if path.suffix.lower() == ".md":
            stats["links"] += len(_relative_links(text))
            _check_links(dest, rel, text, problems)

    if problems:
        raise ExportError(
            "snapshot verification failed:\n  "
            + "\n  ".join(problems[:20])
            + (f"\n  … and {len(problems) - 20} more" if len(problems) > 20 else "")
        )
    return stats


def write_manifest(snapshot: Snapshot, path: Path) -> None:
    lines = [f"# public snapshot: {snapshot.dest}", f"copied: {len(snapshot.copied)}"]
    lines += [f"copied {rel}" for rel in snapshot.copied]
    lines.append(f"excluded: {len(snapshot.excluded)}")
    lines += [f"excluded {rel}" for rel in snapshot.excluded]
    lines.append(f"skipped: {len(snapshot.skipped)}")
    lines += [f"skipped {rel}" for rel in snapshot.skipped]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _git(dest: Path, *args: str) -> None:
    result = subprocess.run(["git", "-C", str(dest), *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise ExportError(
            f"git {' '.join(args)} failed: {result.stderr.decode('utf-8', 'replace').strip()}"
        )


def _identity(dest: Path) -> list[str]:
    """Fallback identity for `git commit` when the machine has none configured.

    A fresh CI runner (and a user who never set `user.email`) has no global identity, so
    the very first commit fails with "Author identity unknown". Use theirs when it exists.
    """
    configured = subprocess.run(  # noqa: S603 — fixed argv, no shell
        ["git", "-C", str(dest), "config", "user.email"], capture_output=True, check=False
    )
    if configured.stdout.strip():
        return []
    return ["-c", "user.name=Desk snapshot", "-c", "user.email=snapshot@localhost"]


def _commit(dest: Path, message: str) -> None:
    _git(dest, *_identity(dest), "commit", "-m", message)


def init_repository(dest: Path, message: str) -> None:
    _git(dest, "init", "-b", "main")
    _git(dest, "add", "-A")
    _commit(dest, message)


def commit_snapshot(dest: Path, message: str) -> bool:
    """Commit the rebuilt tree on top of the existing history. False when nothing changed.

    This is what a release does: the public repository keeps its history (and its remote,
    its forks and any open PR), instead of being rewritten by a force-push every time.
    """
    _git(dest, "add", "-A")
    staged = subprocess.run(  # noqa: S603 — fixed argv, no shell
        ["git", "-C", str(dest), "diff", "--cached", "--quiet"],
        capture_output=True,
        check=False,
    )
    if staged.returncode == 0:
        return False
    _commit(dest, message)
    return True


def push_snapshot(dest: Path) -> None:
    """Push the current branch to its upstream (fails loudly if there is none)."""
    _git(dest, "push")


def format_snapshot(dest: Path, *, python_exe: str | None = None) -> str:
    """Run `ruff format` over the snapshot and verify it, so the first public commit
    is formatted as published.

    The private working tree predates the formatter (its history contains files that
    were never re-formatted), so doing this at export time keeps the two trees from
    drifting in whitespace while leaving the author's review diff untouched.
    Returns a one-line summary; raises ExportError when ruff is unavailable or the
    result does not verify.
    """
    exe = python_exe or sys.executable
    code_root = dest / "desk" / "code"
    if not code_root.is_dir():
        raise ExportError(f"snapshot has no {code_root} — cannot format it")
    run = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [exe, "-m", "ruff", "format", "--no-cache", "."],
        cwd=str(code_root),
        capture_output=True,
        check=False,
    )
    if run.returncode != 0:
        raise ExportError(
            "ruff format failed in the snapshot: "
            + run.stderr.decode("utf-8", "replace").strip()[:500]
        )
    summary = run.stdout.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
    check = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [exe, "-m", "ruff", "format", "--no-cache", "--check", "."],
        cwd=str(code_root),
        capture_output=True,
        check=False,
    )
    if check.returncode != 0:
        raise ExportError(
            "snapshot is still not ruff-format clean after formatting: "
            + check.stdout.decode("utf-8", "replace").strip()[:500]
        )
    return summary[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a publishable snapshot of the repo.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="private repository root (default: derived from this file)",
    )
    parser.add_argument("--dest", type=Path, help="target folder for the snapshot")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PREFIX",
        help="extra path prefix to leave out (repeatable)",
    )
    parser.add_argument(
        "--exclude-from",
        type=Path,
        default=None,
        metavar="FILE",
        help=f"file of extra prefixes, one per line (default: {LOCAL_EXCLUDES_FILE} if present)",
    )
    parser.add_argument("--manifest", type=Path, default=None, help="write a full file list here")
    parser.add_argument("--init-git", action="store_true", help="git init + one initial commit")
    parser.add_argument(
        "--commit",
        action="store_true",
        help="commit the rebuilt tree on top of an existing snapshot repository (a release)",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="push the snapshot to its upstream after committing (needs a configured remote)",
    )
    parser.add_argument(
        "--commit-message",
        default="Publish snapshot",
        help="commit message for --init-git / --commit",
    )
    parser.add_argument("--force", action="store_true", help="clear a non-empty destination first")
    parser.add_argument(
        "--no-format",
        action="store_true",
        help="skip `ruff format` on the snapshot (the public tree is normally formatted)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list what would happen, copy nothing"
    )
    args = parser.parse_args(argv)

    try:
        if args.dry_run:
            repo_root = args.repo_root.resolve()
            local = (
                args.exclude_from
                if args.exclude_from is not None
                else repo_root / LOCAL_EXCLUDES_FILE
            )
            prefixes = (
                DEFAULT_EXCLUDE_PREFIXES
                + read_local_excludes(local)
                + tuple(_norm(item).strip("/") for item in args.exclude)
            )
            files = list_candidate_files(repo_root)
            excluded = [rel for rel in files if _under_any(rel, prefixes)]
            keep = [rel for rel in files if rel not in excluded and not _blocked(rel)]
            print(f"would copy {len(keep)} files, exclude {len(excluded)}")
            for rel in excluded:
                print(f"  exclude {rel}")
            return 0

        if args.dest is None:
            parser.error("--dest is required unless --dry-run is given")

        snapshot = build_snapshot(
            args.repo_root,
            args.dest,
            tuple(args.exclude),
            args.force,
            args.exclude_from,
            keep_git=args.commit,
        )
        if args.manifest:
            write_manifest(snapshot, args.manifest)
        print(
            f"copied {len(snapshot.copied)} files ({snapshot.total_bytes / 1_048_576:.1f} MiB) "
            f"to {snapshot.dest}"
        )
        if not args.no_format:
            print(f"format: {format_snapshot(snapshot.dest)}")
        stats = verify_snapshot(snapshot.dest)
        print(
            f"verify: {stats['files']} files, {stats['text']} text files, "
            f"{stats['links']} documentation links - no blocked paths, no machine paths, "
            "no runtime files, no dead links"
        )
        if snapshot.excluded:
            print(f"excluded {len(snapshot.excluded)} files under:")
            for prefix in snapshot.prefixes:
                print(f"  {prefix}")
        if args.init_git:
            init_repository(snapshot.dest, args.commit_message)
            print("initialised git repository with one commit on 'main'")
        if args.commit:
            if commit_snapshot(snapshot.dest, args.commit_message):
                print(f"committed: {args.commit_message.splitlines()[0]}")
            else:
                print("nothing changed - no commit made")
        if args.push:
            push_snapshot(snapshot.dest)
            print("pushed to upstream")
        return 0
    except ExportError as exc:
        print(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
