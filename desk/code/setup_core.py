"""setup_core — stdlib-only setup logic for the desk bootstrap wizard.

This module MUST run on a fresh machine BEFORE any project dependency is installed
(`uv sync` has not happened yet). That is why it lives at the `desk/code/` root as a
standalone module rather than inside `modules/` — importing `modules.terminal_manager`
would trigger its package `__init__` which pulls in `psutil` (via spawner/monitor) and
the bus/winglet stack, none of which exist before `uv sync`.

Everything here is stdlib-only: locate/download/clone/verify MT5 terminals, probe and
install the global toolchain (`uv`), and sync the project dependencies.

The terminal path mapping is still the single source of truth in
`modules/terminal_manager/terminal_paths.py` — but we load that file DIRECTLY by path
(fallback) when the package cannot be imported (pre-deps). After deps exist the normal
package import is used, so there is exactly one source of truth in both worlds.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Official MetaTrader 5 installer (MetaQuotes CDN). Add broker-hosted mirrors here if
# ever needed; the caller's fallback is always "ask the user to do it themselves".
DEFAULT_DOWNLOAD_URLS: tuple[str, ...] = (
    "https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe",
)

# Common install locations to probe when the user "already has MT5".
COMMON_INSTALL_DIRS: tuple[str, ...] = (
    r"C:\Program Files\MetaTrader 5",
    r"C:\Program Files (x86)\MetaTrader 5",
)

# <repo>/desk/code — this file lives directly in desk/code/.
CODE_ROOT = Path(__file__).resolve().parent

# <repo>/desk — parent of desk/code.
DESK_ROOT = CODE_ROOT.parent

# Locally-vendored runtimes/tools live here (gitignored). The wizard falls back to
# this folder when a tool is NOT resolvable on PATH — so a fresh clone can bootstrap
# itself without relying on the machine's global installs.
VENDORS_ROOT = DESK_ROOT / "vendors"

# Node.js LTS zip (portable, no installer) used as the vendored fallback.
NODE_VERSION = "26.13.0"
NODE_WIN_X64_ZIP = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-win-x64.zip"

# Common Node install locations to probe when the user "already has Node".
COMMON_NODE_DIRS: tuple[str, ...] = (
    r"C:\Program Files\nodejs",
    r"C:\Program Files (x86)\nodejs",
)


class SetupError(RuntimeError):
    """A setup step failed and cannot be auto-recovered."""


# ---------------------------------------------------------------------------
# terminal_paths loading — package import when possible, direct file load otherwise
# ---------------------------------------------------------------------------


def _load_terminal_paths():
    """Load the terminal_paths module (package import, else direct file load)."""
    try:
        import modules.terminal_manager.terminal_paths as tp  # noqa: F401

        return tp
    except ImportError:
        path = CODE_ROOT / "modules" / "terminal_manager" / "terminal_paths.py"
        spec = importlib.util.spec_from_file_location("desk_terminal_paths", path)
        if spec is None or spec.loader is None:  # pragma: no cover — file must exist
            raise SetupError(f"terminal_paths.py not found at {path}") from None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


_tp = _load_terminal_paths()

# Constants (never change) — safe to expose as module-level aliases.
ACCOUNT_IDS: tuple[str, ...] = _tp.ACCOUNT_IDS
EXE_NAME: str = _tp.EXE_NAME


def mt5_home() -> Path:
    """Resolve the MT5 terminals base directory (env → config → default)."""
    return _tp.mt5_home()


def _write_home_config(base: Path, *, config_path: Path | None = None) -> Path:
    target = config_path or _tp.home_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(base), encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Terminal target model + cloning
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TerminalTarget:
    """One canonical terminal slot derived from the account set."""

    account_id: str
    folder: Path
    exe: Path

    @property
    def exists(self) -> bool:
        return self.exe.is_file()


def canonical_targets(home: Path | str | None = None) -> list[TerminalTarget]:
    """The 8 account_id -> terminal-folder targets, from the single source of truth."""
    base = Path(home) if home is not None else mt5_home()
    return [
        TerminalTarget(
            account_id=account_id,
            folder=base / account_id,
            exe=base / account_id / EXE_NAME,
        )
        for account_id in ACCOUNT_IDS
    ]


def missing_targets(
    targets: list[TerminalTarget] | None = None,
    *,
    home: Path | str | None = None,
) -> list[TerminalTarget]:
    """Targets whose terminal64.exe does not exist yet."""
    slots = targets if targets is not None else canonical_targets(home)
    return [t for t in slots if not t.exists]


def set_mt5_home(base: Path | str, *, config_path: Path | None = None) -> Path:
    """Persist the user's chosen MT5 terminals base directory (writes mt5_home.cfg)."""
    resolved = Path(base).expanduser().resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    _write_home_config(resolved, config_path=config_path)
    return resolved


def find_existing_mt5_source() -> Path | None:
    """Probe common install locations for a folder containing terminal64.exe."""
    for raw in COMMON_INSTALL_DIRS:
        folder = Path(raw)
        if (folder / EXE_NAME).is_file():
            return folder
    return None


def is_valid_source(folder: Path | str) -> bool:
    """True if `folder` looks like an MT5 install (contains terminal64.exe)."""
    return (Path(folder) / EXE_NAME).is_file()


def clone_one(source: Path, target: TerminalTarget, *, overwrite: bool = False) -> bool:
    """Copy the source install folder to one target folder. Returns True if done."""
    if target.exists and not overwrite:
        return True
    if target.folder.exists() and not overwrite:
        raise SetupError(
            f"{target.folder} exists but has no {EXE_NAME}; remove it or use --overwrite"
        )
    if target.folder.exists() and overwrite:
        shutil.rmtree(target.folder)
    shutil.copytree(source, target.folder)
    if not target.exists:
        raise SetupError(f"copied {source} -> {target.folder} but {EXE_NAME} missing")
    return True


def clone_all(
    source: Path | str,
    *,
    overwrite: bool = False,
    targets: list[TerminalTarget] | None = None,
    on_progress: Callable[[int, int, TerminalTarget], bool | None] | None = None,
) -> list[TerminalTarget]:
    """Clone the source install to every target. Returns the targets.

    `on_progress(done, total, target)` is called before and after each terminal;
    returning False aborts (raises SetupError) — that is the wizard's Cancel hook.
    """
    src = Path(source)
    if not is_valid_source(src):
        raise SetupError(f"source is not a valid MT5 install: {src}")
    slots = targets if targets is not None else canonical_targets()
    total = len(slots)
    for index, target in enumerate(slots):
        if on_progress is not None and on_progress(index, total, target) is False:
            raise SetupError("cancelled by user")
        clone_one(src, target, overwrite=overwrite)
        if on_progress is not None:
            on_progress(index + 1, total, target)
    return slots


# ---------------------------------------------------------------------------
# Download (installer) with fallback chain
# ---------------------------------------------------------------------------


def download_mt5_setup(
    dest: Path | str,
    *,
    urls: tuple[str, ...] = DEFAULT_DOWNLOAD_URLS,
    timeout_s: float = 30.0,
    on_progress: object | None = None,
) -> Path:
    """Download the MT5 installer to `dest`, trying each URL in order.

    `on_progress`, if given, is called as `on_progress(bytes_done, bytes_total)`.
    Raises SetupError if every URL fails — the caller should then tell the user to
    download the installer manually.

    Uses `curl.exe` on Windows when available: it verifies TLS via the OS
    certificate store (Schannel), avoiding the `CERTIFICATE_VERIFY_FAILED` error
    that Python's `urllib` hits on machines without a configured CA bundle.
    """
    out = Path(dest)
    out.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for url in urls:
        try:
            _download_one(url, out, timeout_s=timeout_s, on_progress=on_progress)
        except Exception as exc:  # noqa: BLE001 — try the next source
            last_error = exc
            continue
        # A hash mismatch is authoritative: do not fall through to another URL.
        _verify_download(out, "DESK_MT5_SHA256", "MT5 installer")
        return out
    raise SetupError(
        f"could not download MT5 installer from any of {len(urls)} source(s); "
        f"last error: {last_error}. Please download it manually."
    )


def _download_one(url: str, dest: Path, *, timeout_s: float, on_progress: object | None) -> None:
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if curl:
        _download_via_curl(curl, url, dest, timeout_s=timeout_s)
        if on_progress is not None:
            on_progress(dest.stat().st_size, dest.stat().st_size)  # type: ignore[operator]
        return
    _download_via_urllib(url, dest, timeout_s=timeout_s, on_progress=on_progress)


def _download_via_curl(curl: str, url: str, dest: Path, *, timeout_s: float) -> None:
    """Download via curl (Schannel on Windows = OS cert store, no CA-bundle issue)."""
    result = subprocess.run(
        [
            curl,
            "--fail",  # non-zero exit on HTTP error
            "--location",  # follow redirects
            "--silent",
            "--show-error",
            "--connect-timeout",
            str(int(timeout_s)),
            "--output",
            str(dest),
            url,
        ],
        capture_output=True,
    )
    if result.returncode != 0:
        raise SetupError(
            f"curl download failed ({result.returncode}): "
            f"{(result.stderr or b'').decode('utf-8', errors='replace').strip()}"
        )


def _download_via_urllib(
    url: str, dest: Path, *, timeout_s: float, on_progress: object | None
) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "desk-platform-setup/1.0"})
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with open(dest, "wb") as handle:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if on_progress is not None:
                    on_progress(done, total)  # type: ignore[operator]


def launch_installer(path: Path | str) -> None:
    """Launch the MT5 installer (or any executable) with the OS default handler.

    On Windows this uses the shell (`start`), so the installer runs with a proper
    GUI and elevation prompt. The user still clicks through the installer wizard —
    MT5 has no supported silent-install switch — but they never have to find the
    downloaded file themselves.
    """
    exe = Path(path)
    if os.name == "nt":  # Windows — use the shell so UAC/elevation works correctly
        os.startfile(str(exe))  # type: ignore[attr-defined]
    else:
        subprocess.Popen([str(exe)])  # pragma: no cover — MT5 is Windows-only


def wait_for_mt5_source(
    *,
    timeout_s: float = 600.0,
    poll_s: float = 2.0,
    on_poll: object | None = None,
) -> Path | None:
    """Poll for an MT5 install appearing, for `timeout_s`.

    `on_poll`, if given, is called as `on_poll(elapsed_s, timeout_s)` each cycle so
    the caller can drive a progress bar. Returns the first valid source folder, or
    None on timeout. Used after launching the installer — the wizard just waits
    until the user finishes clicking through the installer, then picks up the
    result automatically.
    """
    import time

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        found = find_existing_mt5_source()
        if found is not None:
            return found
        if on_poll is not None:
            on_poll(timeout_s - (deadline - time.time()), timeout_s)  # type: ignore[operator]
        time.sleep(poll_s)
    return find_existing_mt5_source()


def credentials_db_path(state_dir: Path | str | None = None) -> Path:
    """Shared DPAPI credentials database (same location the operator reads)."""
    root = Path(state_dir) if state_dir is not None else DESK_ROOT / "state"
    return root / "dbs" / "credentials.db"


def _credentials_db_path() -> Path:  # backwards-compatible alias
    return credentials_db_path()


def has_credentials(state_dir: Path | str | None = None) -> bool:
    """True if a credentials.db exists (i.e. broker logins were set up)."""
    return credentials_db_path(state_dir).is_file()


def choose_brain(state_dir: Path | str | None = None) -> str:
    """Pick the right brain for this machine's current state.

    - No credentials  -> `desk_run` (paper-only pilot; MT5 candle-feed is optional
      there, so it boots with zero broker setup).
    - Credentials     -> `operator` (unified paper + demo/live; requires MT5).
    """
    return "operator" if has_credentials(state_dir) else "desk_run"


def launch_platform(brain: str | None = None, *, state_dir: Path | str | None = None) -> str:
    """Start the desk platform (brain + cockpit) via the run_ui.ps1 launcher.

    The launcher starts the brain DETACHED (independent of the UI) and opens the
    Electron cockpit in its own window. We launch it via the shell and return
    immediately — the wizard does not wait for the platform to come up.

    `brain` defaults to a smart choice: `operator` when credentials exist, else
    `desk_run` (paper-only). Returns the brain that was launched so the caller can
    tell the user what to expect.
    """
    chosen = brain or choose_brain(state_dir)
    launcher = CODE_ROOT / "scripts" / "run_ui.ps1"
    if os.name == "nt":
        subprocess.Popen(
            [
                "powershell",
                "-ExecutionPolicy",
                "ByPass",
                "-File",
                str(launcher),
                "-Brain",
                chosen,
            ],
            cwd=CODE_ROOT,
        )
    else:  # pragma: no cover — MT5/Windows only
        subprocess.Popen(["pwsh", "-File", str(launcher), "-Brain", chosen], cwd=CODE_ROOT)
    return chosen


# ---------------------------------------------------------------------------
# AutoTrading — runs the Ctrl+E UI-automation per account, unattended
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoTradingResult:
    account_id: str
    ok: bool
    detail: str = ""


def enable_autotrading(
    accounts: list[str] | tuple[str, ...],
    *,
    code_root: Path | str | None = None,
    per_account_timeout_s: float = 120.0,
    log: Callable[[str], None] | None = None,
) -> list[AutoTradingResult]:
    """Enable AutoTrading on each account's terminal by running the existing script.

    This is still MT5 UI-automation (Ctrl+E), so the terminals must be open and
    logged in. It runs the proven `scripts.enable_autotrading` unattended and
    reports per-account success/failure instead of making the user type commands.
    """
    emit = log or (lambda _msg: None)
    root = Path(code_root) if code_root is not None else CODE_ROOT
    python = root / ".venv" / "Scripts" / "python.exe"
    if not python.is_file():
        raise SetupError(f"venv python not found at {python}; run the dependency step first")

    results: list[AutoTradingResult] = []
    for account in accounts:
        emit(f"Enabling AutoTrading on {account} ...")
        try:
            proc = subprocess.run(
                [
                    str(python),
                    "-u",
                    "-m",
                    "scripts.enable_autotrading",
                    "--account",
                    account,
                ],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=per_account_timeout_s,
            )
        except subprocess.TimeoutExpired:
            detail = f"timed out after {per_account_timeout_s:.0f}s"
            emit(f"{account}: {detail}")
            results.append(AutoTradingResult(account, False, detail))
            continue
        except OSError as exc:
            emit(f"{account}: {exc}")
            results.append(AutoTradingResult(account, False, str(exc)))
            continue

        lines = [
            line.strip() for line in (proc.stdout or proc.stderr or "").splitlines() if line.strip()
        ]
        detail = lines[-1] if lines else ""
        ok = proc.returncode == 0
        emit(f"{account}: {'OK' if ok else 'FAILED'} {detail}".strip())
        results.append(AutoTradingResult(account, ok, detail))
    return results


# ---------------------------------------------------------------------------
# Global toolchain: probe + install + sync
# ---------------------------------------------------------------------------


def check_dependencies() -> dict[str, object]:
    """Probe the global toolchain, without raising. Returns {tool: info-dict}."""
    result: dict[str, object] = {}

    result["python"] = {
        "ok": True,
        "version": sys.version.split()[0],
        "exe": sys.executable,
    }
    uv = _find_uv()
    result["uv"] = {"ok": uv is not None, "path": str(uv) if uv else None}
    pip = shutil.which("pip") or shutil.which("pip3")
    result["pip"] = {"ok": pip is not None, "path": pip}
    git = shutil.which("git")
    result["git"] = {"ok": git is not None, "path": git}
    node = _find_node()
    result["node"] = {"ok": node is not None, "path": str(node) if node else None}

    try:
        import MetaTrader5  # noqa: F401

        result["mt5_python_package"] = {
            "ok": True,
            "version": getattr(MetaTrader5, "__version__", "unknown"),
        }
    except ImportError:
        result["mt5_python_package"] = {"ok": False}

    return result


def _find_uv() -> Path | None:
    """Locate the uv executable, covering every common install route.

    Order: PATH (covers pipx/cargo/msi + fresh sessions), then per-user install dirs,
    then the winget Packages folder (winget installs land there and may NOT refresh
    PATH within the current process — a fresh `shutil.which` would miss it).
    """
    found = shutil.which("uv")
    if found:
        return Path(found)
    for candidate in (
        Path.home() / ".local" / "bin" / "uv.exe",
        Path.home() / ".cargo" / "bin" / "uv.exe",
        Path.home() / ".local" / "bin" / "uv",
    ):
        if candidate.is_file():
            return candidate
    # winget installs to %LOCALAPPDATA%\Microsoft\WinGet\Packages\<pkg>\uv.exe
    win_get_packages = (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        / "Microsoft"
        / "WinGet"
        / "Packages"
    )
    if win_get_packages.is_dir():
        for pkg in win_get_packages.glob("astral-sh.uv*"):
            exe = pkg / "uv.exe"
            if exe.is_file():
                return exe
    return None


def ensure_uv() -> Path:
    """Return the uv path, installing it first if missing."""
    found = _find_uv()
    if found is not None:
        return found
    return install_uv()


def install_uv() -> Path:
    """Install `uv` globally: winget first, then the official PowerShell installer.

    Raises SetupError if both routes fail. Returns the resolved uv path.
    """
    # Route 1: winget (clean, no shell profile hacks)
    try:
        subprocess.run(
            [
                "winget",
                "install",
                "--id",
                "astral-sh.uv",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
                "--silent",
            ],
            check=True,
            timeout=300,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        # Route 2: the official PowerShell installer pipes a remote script into
        # `iex` with the execution policy bypassed. That is a code-execution path
        # with no integrity check, so it is opt-in (audit M16).
        if (os.environ.get("DESK_ALLOW_REMOTE_UV_INSTALL") or "") != "1":
            raise SetupError(
                "could not install uv automatically (winget unavailable).\n"
                "Install it manually from https://docs.astral.sh/uv/#installation and "
                "restart the setup.\n"
                "Or re-run with DESK_ALLOW_REMOTE_UV_INSTALL=1 to let the wizard pipe "
                "astral.sh/uv/install.ps1 into PowerShell (unverified remote script)."
            ) from None
        try:
            subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "ByPass",
                    "-Command",
                    "irm https://astral.sh/uv/install.ps1 | iex",
                ],
                check=True,
                timeout=300,
            )
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise SetupError(
                "could not install uv automatically. Please install it manually from "
                "https://docs.astral.sh/uv/#installation and restart the setup."
            ) from exc

    resolved = _find_uv()
    if resolved is None:
        raise SetupError(
            "uv was installed but not found on PATH. Please restart your terminal/session "
            "and run the setup again."
        )
    return resolved


def sync_project(code_root: Path | None = None) -> int:
    """Install the project's Python dependencies with `uv sync`. Returns exit code."""
    root = code_root or CODE_ROOT
    uv = ensure_uv()
    return subprocess.run([str(uv), "sync"], cwd=root).returncode


# ---------------------------------------------------------------------------
# Node.js: probe -> vendored local copy (vendors/) when not on PATH
# ---------------------------------------------------------------------------


def _vendored_node(vendors_root: Path | None = None) -> Path | None:
    """Node.exe inside vendors/node/, if present (any depth — the zip nests one dir)."""
    node_root = (vendors_root or VENDORS_ROOT) / "node"
    if not node_root.is_dir():
        return None
    for exe in node_root.glob("**/node.exe"):
        if exe.is_file():
            return exe
    return None


def _find_node(vendors_root: Path | None = None) -> Path | None:
    """Locate node.exe: the vendored copy first, then PATH, then common install dirs.

    Vendored wins on purpose: setup pins the Node the cockpit was built against, so a
    machine with an older `node` on PATH cannot quietly run `npm ci` with the wrong
    major version. (This only surfaced on a runner that *has* Node preinstalled.)
    """
    vendored = _vendored_node(vendors_root)
    if vendored is not None:
        return vendored
    found = shutil.which("node")
    if found:
        return Path(found)
    for base in COMMON_NODE_DIRS:
        exe = Path(base) / "node.exe"
        if exe.is_file():
            return exe
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_download(path: Path, env_var: str, label: str) -> None:
    """Verify a downloaded binary against an operator-pinned SHA-256.

    The wizard downloads and then executes Node / the MT5 installer. Pinning the
    hash (`DESK_NODE_ZIP_SHA256`, `DESK_MT5_SHA256`) makes a tampered CDN/DNS
    response fail loudly instead of turning setup into arbitrary code execution
    (audit M16). Without a pin we warn — installing still works offline-first.
    """
    expected = (os.environ.get(env_var) or "").strip().lower()
    actual = _sha256_file(path)
    if expected:
        if actual != expected:
            path.unlink(missing_ok=True)
            raise SetupError(
                f"{label}: SHA-256 mismatch\n  expected {expected}\n  got      {actual}\n"
                f"The download was discarded. Check your network and retry."
            )
        return
    print(
        f"[setup] WARNING: {label} downloaded without a pinned hash. "
        f"Set {env_var} = {actual} in your environment to pin this build."
    )


def vendor_node(vendors_root: Path | None = None) -> Path:
    """Download the portable Node zip into vendors/node/ and return node.exe.

    This is the "local copy" install route: no installer, no PATH change, fully
    contained under the gitignored vendors/ folder. Idempotent — skips the download
    when a vendored node already exists.
    """
    existing = _vendored_node(vendors_root)
    if existing is not None:
        return existing

    node_root = (vendors_root or VENDORS_ROOT) / "node"
    node_root.mkdir(parents=True, exist_ok=True)
    zip_path = node_root / f"node-v{NODE_VERSION}-win-x64.zip"

    if not zip_path.exists():
        try:
            urllib.request.urlretrieve(NODE_WIN_X64_ZIP, zip_path)
        except Exception as exc:  # noqa: BLE001
            zip_path.unlink(missing_ok=True)
            raise SetupError(
                f"could not download Node from {NODE_WIN_X64_ZIP}: {exc}\n"
                "Install Node.js manually (https://nodejs.org) and restart the setup."
            ) from exc
        _verify_download(zip_path, "DESK_NODE_ZIP_SHA256", "Node zip")

    try:
        shutil.unpack_archive(zip_path, extract_dir=node_root)
    except Exception as exc:  # noqa: BLE001
        raise SetupError(f"could not extract {zip_path}: {exc}") from exc
    finally:
        zip_path.unlink(missing_ok=True)

    node_exe = _vendored_node(vendors_root)
    if node_exe is None:
        raise SetupError("Node was unpacked but node.exe was not found under vendors/node/.")
    return node_exe


def ensure_node(vendors_root: Path | None = None) -> Path:
    """Return the node.exe path, vendoring a local copy first if missing."""
    found = _find_node(vendors_root)
    if found is not None:
        return found
    return vendor_node(vendors_root)


UI_LOCK_STAMP = ".desk_lock_hash"


def _lock_hash(ui_dir: Path) -> str | None:
    lock = ui_dir / "package-lock.json"
    if not lock.is_file():
        return None
    return hashlib.sha256(lock.read_bytes()).hexdigest()


def ui_deps_current(ui_dir: Path | None = None) -> bool:
    """True when node_modules was installed from the current package-lock.json."""
    root = ui_dir or (CODE_ROOT / "ui")
    stamp = root / "node_modules" / UI_LOCK_STAMP
    expected = _lock_hash(root)
    if expected is None or not stamp.is_file():
        return False
    try:
        return stamp.read_text(encoding="utf-8").strip() == expected
    except OSError:
        return False


def _is_busy_error(output: str) -> bool:
    haystack = output.lower()
    return any(
        marker in haystack for marker in ("ebusy", "eperm", "operation rejected", "being used")
    )


def _output_tail(output: str, lines: int = 20) -> str:
    text = "\n".join(line for line in output.splitlines() if line.strip())
    tail = text.splitlines()[-lines:]
    return "\n".join(tail)


def sync_ui_deps(
    node_exe: Path | None = None,
    *,
    ui_dir: Path | None = None,
    force: bool = False,
    log: Callable[[str], None] | None = None,
) -> None:
    """Install the UI (renderer) dependencies with `npm ci`.

    Skips the install when node_modules already matches the current
    package-lock.json (``force=True`` overrides). Runs npm via the resolved node's
    bundled npm-cli.js (no PATH dependency). On Windows file locks (Electron/vite
    still running) it retries once, then raises with an actionable message.

    Raises SetupError on failure so the wizard can show the real reason.
    """
    emit = log or (lambda _msg: None)
    node = node_exe or ensure_node()
    root = ui_dir or (CODE_ROOT / "ui")
    if not (root / "package.json").exists():
        raise SetupError(f"ui package.json not found at {root}")

    expected_hash = _lock_hash(root)
    if not force and ui_deps_current(root):
        emit("UI dependencies already match package-lock.json — skipping npm ci")
        _ensure_electron_binary(root)
        return

    npm_cli = node.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not npm_cli.is_file():
        # Vendored zip layout: node.exe sits next to node_modules/npm/bin/npm-cli.js
        npm_cli = node.parent.parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if not npm_cli.is_file():
        raise SetupError(f"npm-cli.js not found next to {node}")

    # Electron's postinstall spawns `node` via cmd, so the vendored node dir must be
    # on PATH for the child processes. Prepend it (don't clobber the existing PATH).
    env = os.environ.copy()
    env["PATH"] = str(node.parent) + os.pathsep + env.get("PATH", "")

    last_output = ""
    for attempt in (1, 2):
        emit(f"Running npm ci (attempt {attempt}) ...")
        result = subprocess.run(
            [str(node), str(npm_cli), "ci"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode == 0:
            if expected_hash is not None:
                stamp = root / "node_modules" / UI_LOCK_STAMP
                try:
                    stamp.parent.mkdir(parents=True, exist_ok=True)
                    stamp.write_text(expected_hash, encoding="utf-8")
                except OSError:
                    pass  # the install itself succeeded; a missing stamp only costs a re-run
            _ensure_electron_binary(root)
            return

        last_output = f"{result.stdout or ''}\n{result.stderr or ''}"
        if attempt == 1 and _is_busy_error(last_output):
            emit("npm ci hit a Windows file lock — waiting 2s and retrying once")
            time.sleep(2)
            continue
        break

    hint = ""
    if _is_busy_error(last_output):
        hint = (
            "\n\nWindows file lock: close the desk cockpit (Electron) and any vite "
            "dev-server, then retry."
        )
    raise SetupError(f"`npm ci` failed:\n{_output_tail(last_output)}{hint}")


def _safe_extractall(zf, dest: Path) -> None:  # noqa: ANN001 — zipfile.ZipFile
    """Extract a zip, refusing members that would escape `dest` (zip-slip).

    The Electron zip comes from a local download cache: a tampered/replaced file
    must not be able to write outside the extraction directory (audit L4).
    """
    root = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if target != root and root not in target.parents:
            raise ValueError(f"unsafe zip member: {member.filename!r}")
    zf.extractall(dest)


def _ensure_electron_binary(ui_dir: Path) -> None:
    """Make sure node_modules/electron/dist/electron.exe exists AND path.txt is valid.

    npm's install-scripts allowlist can leave electron's postinstall unapproved, in
    which case `dist/electron.exe` is never extracted even though @electron/get
    already downloaded the zip into the local cache. Fall back to that cache so a
    fresh bootstrap never needs manual file surgery to run the desktop app.

    Separately, electron's `index.js` refuses to start ("Electron failed to install
    correctly") unless `path.txt` names the binary inside `dist/` — even when the
    exe itself is present — so we (re)write that file whenever it is missing/empty.
    """
    import json as _json  # noqa: PLC0415 — stdlib, lazy to keep the module import light
    import zipfile  # noqa: PLC0415 — stdlib, lazy to keep the module import light

    electron_pkg = ui_dir / "node_modules" / "electron" / "package.json"
    path_txt = ui_dir / "node_modules" / "electron" / "path.txt"
    dist_exe = ui_dir / "node_modules" / "electron" / "dist" / "electron.exe"

    if not dist_exe.is_file():
        version: str | None = None
        if electron_pkg.is_file():
            version = _json.loads(electron_pkg.read_text(encoding="utf-8")).get("version")

        cache = (
            Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
            / "electron"
            / "Cache"
        )
        if cache.is_dir():
            zips = list(cache.glob("**/electron-v*-win32-x64.zip"))
            if version:
                zips.sort(key=lambda z: (version in z.name, z.stat().st_mtime), reverse=True)

            dist_dir = dist_exe.parent
            tmp = dist_dir.parent / "_tmp_electron_extract"
            for z in zips:
                shutil.rmtree(tmp, ignore_errors=True)
                try:
                    with zipfile.ZipFile(z) as zf:
                        _safe_extractall(zf, tmp)
                except Exception:  # noqa: BLE001 — corrupt/unsafe cache entry; try the next zip
                    continue
                if not (tmp / "electron.exe").is_file():
                    continue
                shutil.rmtree(dist_dir, ignore_errors=True)
                dist_dir.mkdir(parents=True, exist_ok=True)
                for item in tmp.iterdir():
                    shutil.move(str(item), str(dist_dir / item.name))
                shutil.rmtree(tmp, ignore_errors=True)
                break
            shutil.rmtree(tmp, ignore_errors=True)

    # electron's index.js reads `path.txt` and throws "Electron failed to install
    # correctly" when the file is missing or empty — even if dist/electron.exe exists.
    if dist_exe.is_file():
        try:
            if not path_txt.is_file() or not path_txt.read_text(encoding="utf-8").strip():
                path_txt.write_text("electron.exe", encoding="utf-8")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Setup log — every wizard run leaves a file the user can send along
# ---------------------------------------------------------------------------


class SetupLog:
    """Append-only setup log plus a bounded in-memory tail for diagnostics.

    Stdlib-only by design (this module runs before any dependency is installed).
    """

    def __init__(
        self,
        path: Path | str,
        *,
        mirror: Callable[[str], None] | None = None,
        memory_lines: int = 500,
    ) -> None:
        self.path = Path(path)
        self._memory: deque[str] = deque(maxlen=memory_lines)
        self._mirror = mirror
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, level: str, message: str) -> None:
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {level:<5} {message}"
        self._memory.append(line)
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass  # never fail the setup because logging failed
        if self._mirror is not None:
            with contextlib.suppress(Exception):
                self._mirror(line)

    def info(self, message: str) -> None:
        self.write("INFO", message)

    def warn(self, message: str) -> None:
        self.write("WARN", message)

    def error(self, message: str) -> None:
        self.write("ERROR", message)

    def tail(self, limit: int = 200) -> list[str]:
        return list(self._memory)[-limit:]

    def dump(self, limit: int = 200) -> str:
        return "\n".join(self.tail(limit))


def setup_log_path(state_dir: Path | str | None = None) -> Path:
    root = Path(state_dir) if state_dir is not None else _tp.state_dir()
    return root / "logs" / "setup.log"


# ---------------------------------------------------------------------------
# Preflight — catch the classic first-run failures before touching anything
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreflightIssue:
    code: str
    message: str
    blocking: bool = True


def _running_terminal_paths() -> list[str]:
    """Executable paths of running terminal64.exe processes ([] when unknown)."""
    if os.name != "nt":
        return []
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='terminal64.exe'\" "
        "| Select-Object -ExpandProperty ExecutablePath"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def running_targets(home: Path | str | None = None) -> list[TerminalTarget]:
    """Canonical targets whose terminal64.exe is currently running."""
    running = {path.lower() for path in _running_terminal_paths()}
    if not running:
        return []
    return [t for t in canonical_targets(home) if str(t.exe).lower() in running]


def preflight(
    home: Path | str | None = None,
    *,
    source: Path | str | None = None,
    min_free_gb: float = 5.0,
) -> list[PreflightIssue]:
    """Return blocking/non-blocking problems for the chosen install location."""
    base = Path(home) if home is not None else mt5_home()
    issues: list[PreflightIssue] = []

    try:
        base.mkdir(parents=True, exist_ok=True)
        probe = base / ".desk_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        issues.append(PreflightIssue("home_not_writable", f"{base} is not writable: {exc}"))

    try:
        free_gb = shutil.disk_usage(base).free / (1024**3)
        if free_gb < min_free_gb:
            issues.append(
                PreflightIssue(
                    "low_disk_space",
                    f"only {free_gb:.1f} GB free at {base} (need ~{min_free_gb:.0f} GB)",
                )
            )
    except OSError:
        pass

    if source is not None:
        src = Path(source)
        if not is_valid_source(src):
            issues.append(PreflightIssue("invalid_source", f"{src} does not contain {EXE_NAME}"))
        else:
            try:
                src.resolve().relative_to(base.resolve())
                issues.append(
                    PreflightIssue(
                        "source_inside_home",
                        f"source {src} is inside the target folder {base}; pick the "
                        "original MT5 installation",
                    )
                )
            except ValueError:
                pass

    running = running_targets(base)
    if running:
        issues.append(
            PreflightIssue(
                "terminals_running",
                "close these MT5 terminals first: " + ", ".join(t.account_id for t in running),
            )
        )

    if str(base).startswith("\\\\"):
        issues.append(
            PreflightIssue(
                "network_share",
                f"{base} looks like a network share; MT5 over SMB is slow and "
                "unreliable — a local folder is strongly recommended",
                blocking=False,
            )
        )
    return issues


# ---------------------------------------------------------------------------
# Install-state detection — lets the wizard offer First install / Update / Repair
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallState:
    code_root: Path
    venv_python: bool
    ui_node_modules: bool
    ui_build: bool
    electron_binary: bool
    terminals_present: int
    terminals_total: int
    credentials: bool

    @property
    def terminals_complete(self) -> bool:
        return self.terminals_present >= self.terminals_total

    @property
    def platform_ready(self) -> bool:
        return self.venv_python and self.ui_node_modules and self.electron_binary


def detect_state(
    *,
    home: Path | str | None = None,
    code_root: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> InstallState:
    """Snapshot what is already installed, so the wizard can skip work."""
    root = Path(code_root) if code_root is not None else CODE_ROOT
    ui = root / "ui"
    targets = canonical_targets(home)
    return InstallState(
        code_root=root,
        venv_python=(root / ".venv" / "Scripts" / "python.exe").is_file(),
        ui_node_modules=(ui / "node_modules").is_dir(),
        ui_build=(ui / "dist" / "index.html").is_file(),
        electron_binary=(ui / "node_modules" / "electron" / "dist" / "electron.exe").is_file(),
        terminals_present=sum(1 for t in targets if t.exists),
        terminals_total=len(targets),
        credentials=has_credentials(state_dir),
    )


def suggest_mode(state: InstallState) -> str:
    """`first_install` | `repair` | `ready` — what the wizard should propose."""
    if not state.venv_python or not state.ui_node_modules:
        return "first_install"
    if not state.terminals_complete or not state.electron_binary:
        return "repair"
    return "ready"
