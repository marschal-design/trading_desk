"""setup_desk — GUI wizard that prepares the 8 portable MT5 terminals on this machine.

Flow (digibeet-proof):
  1. Choose WHERE the MT5 terminals live (C: or D:) — persisted to mt5_home.cfg.
  2. Probe the toolchain; AUTO-INSTALL uv if missing, then `uv sync` the deps.
  3. Clone one MT5 source install to the 8 terminal slots (or download the installer
     first if the user has no MT5 yet).
  4. Verify and hand off to the rest of the setup chain (credentials, AutoTrading,
     symbol discovery).

tkinter only (stdlib) — no third-party GUI dependency. Imports `setup_core` (also
stdlib-only) directly so the wizard runs on a fresh machine BEFORE any dependency is
installed (importing `modules.terminal_manager` would pull in psutil/bus).

All dialogs are custom (not `messagebox`) so the buttons are ENGLISH on every locale
and the layout looks like a proper dialog box, not a system notification.

Usage:
    python -m scripts.setup_desk
"""

from __future__ import annotations

import os
import queue
import sys
import threading
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import filedialog, ttk
except ImportError:  # pragma: no cover — headless / non-Windows
    tk = None  # type: ignore[assignment]

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# Guard: if launched directly (python scripts/setup_desk.py), Python puts this
# script's dir on sys.path — where scripts/operator.py shadows the stdlib
# `operator` module and breaks tkinter. Remove it so stdlib imports stay clean.
_SCRIPT_DIR = str(_HERE)
while _SCRIPT_DIR in sys.path:
    sys.path.remove(_SCRIPT_DIR)

# ruff: noqa: E402
import setup_core as msetup  # noqa: E402

# --- palette -----------------------------------------------------------------
_BG = "#f4f6f9"  # window background
_ACCENT = "#1a73e8"  # primary blue
_DANGER = "#c5221f"  # error red
_TEXT = "#202124"


def _center(win: tk.Misc) -> None:
    """Center a window, then raise it to the foreground (Windows-safe)."""
    win.update_idletasks()
    w, h = win.winfo_width(), win.winfo_height()
    x = (win.winfo_screenwidth() - w) // 2
    y = (win.winfo_screenheight() - h) // 3
    win.geometry(f"+{x}+{y}")
    win.lift()
    win.focus_force()
    win.attributes("-topmost", True)
    win.after(150, lambda: win.attributes("-topmost", False))


def _pick_directory(parent: tk.Tk, title: str) -> str | None:
    """Open a folder-picker that reliably appears on top (Windows-safe)."""
    parent.lift()
    parent.attributes("-topmost", True)
    try:
        return filedialog.askdirectory(parent=parent, title=title)
    finally:
        parent.attributes("-topmost", False)


def _dialog(
    parent: tk.Tk,
    title: str,
    body: str,
    *,
    buttons: tuple[str, ...] = ("OK",),
    accent: str = _ACCENT,
    cancel_index: int | None = None,
) -> str | None:
    """Show a custom modal dialog with English buttons. Returns the clicked label.

    Closing the window (X / Escape) returns:
      - `buttons[cancel_index]` if `cancel_index` is set (graceful "cancel" action)
      - `None` otherwise (true abort)

    The last button in `buttons` is styled as the primary/accent button.
    """
    win = tk.Toplevel(parent)
    win.title(title)
    win.configure(bg=_BG)
    win.resizable(False, False)
    win.transient(parent)
    # Map the window BEFORE grab_set: grabbing an unmapped Toplevel whose parent
    # is hidden can raise "grab failed: window not viewable" or leave the window
    # invisible — the classic "wizard hangs with no popup" bug.
    win.update_idletasks()
    win.deiconify()
    win.grab_set()

    result: dict[str, str | None] = {"value": None}
    cancel_label = (
        buttons[cancel_index]
        if cancel_index is not None and 0 <= cancel_index < len(buttons)
        else None
    )

    frame = ttk.Frame(win, padding=20)
    frame.pack(fill="both", expand=True)

    # accent title row
    ttk.Label(
        frame,
        text=title,
        font=("Segoe UI", 12, "bold"),
        foreground=accent,
        background=_BG,
    ).pack(anchor="w")
    ttk.Separator(win, orient="horizontal").pack(fill="x", padx=20, pady=(10, 14))

    # body text
    ttk.Label(
        frame,
        text=body,
        font=("Segoe UI", 10),
        foreground=_TEXT,
        background=_BG,
        justify="left",
        wraplength=460,
    ).pack(anchor="w")

    # buttons row (right-aligned; last button = primary)
    btn_row = ttk.Frame(frame)
    btn_row.pack(fill="x", pady=(18, 0))

    def _choose(label: str) -> None:
        result["value"] = label
        win.destroy()

    for i, label in enumerate(buttons):
        btn = ttk.Button(btn_row, text=label, command=lambda choice=label: _choose(choice))
        btn.pack(side="right", padx=(8, 0))
        if i == len(buttons) - 1:
            btn.configure(default="active")  # Enter key activates the primary button

    def _close() -> None:
        result["value"] = cancel_label
        win.destroy()

    win.bind("<Escape>", lambda e: _close())
    win.protocol("WM_DELETE_WINDOW", _close)
    _center(win)
    parent.wait_window(win)
    return result["value"]


def _info(parent: tk.Tk, title: str, body: str) -> None:
    _dialog(parent, title, body, buttons=("OK",), accent=_ACCENT)


def _error(parent: tk.Tk, title: str, body: str) -> None:
    _dialog(parent, title, body, buttons=("OK",), accent=_DANGER)


def _yes_no(parent: tk.Tk, title: str, body: str) -> bool | None:
    """English Yes/No. Returns True/False, or None on window close."""
    ans = _dialog(
        parent,
        title,
        body,
        buttons=("No", "Yes"),
        accent=_ACCENT,
        cancel_index=0,  # window close == "No"
    )
    if ans == "Yes":
        return True
    if ans == "No":
        return False
    return None


class _SetupWindow:
    """The wizard window. Runs the whole flow on the main thread except downloads."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.source: Path | None = None
        self.log = msetup.SetupLog(msetup.setup_log_path())
        self.force_deps = False

    def _log_info(self, message: str) -> None:
        self.log.info(message)

    def _log_warn(self, message: str) -> None:
        self.log.warn(message)

    def _run_async(self, progress: _ProgressDialog | _BusyDialog, work) -> dict[str, object]:
        """Run `work` in a daemon thread, safely bridged to the tkinter main loop.

        tkinter widgets may ONLY be touched from the main thread — a worker thread
        calling `root.after()` or `progress.update()` raises `RuntimeError: main
        thread is not in main loop`. Instead the worker writes into a `queue.Queue`
        and the main loop drains it via `root.after()` polling (which runs during
        `wait_window`). Returns the result dict the worker stored.

        `work(result, on_progress)` must write its outcome into `result` and MAY call
        `on_progress(done, total)` for byte-progress (e.g. the download).
        """
        q: queue.Queue = queue.Queue()
        result: dict[str, object] = {}
        done_flag: list[bool] = [False]

        def on_progress(done: int, total: int) -> None:
            q.put(("progress", done, total))

        def runner() -> None:
            try:
                work(result, on_progress)
            except Exception as exc:  # noqa: BLE001
                result["ok"] = False
                result["error"] = str(exc)
                self.log.error(str(exc))
            finally:
                q.put(("done", None, None))

        def pump() -> None:
            try:
                while True:
                    kind, a, b = q.get_nowait()
                    if kind == "progress":
                        progress.update(a, b)
                    elif kind == "done":
                        done_flag[0] = True
            except queue.Empty:
                pass
            if done_flag[0]:
                progress.close()
                return
            self.root.after(50, pump)

        threading.Thread(target=runner, daemon=True).start()
        self.root.after(50, pump)
        self.root.wait_window(progress.window)
        return result

    def _ask_existing(self) -> Path | None:
        """Point at an existing MT5 install. Returns folder, or None to abort."""
        existing = msetup.find_existing_mt5_source()
        if existing is not None:
            use = _yes_no(
                self.root,
                "MetaTrader 5 found",
                f"An MT5 installation was found at:\n\n  {existing}\n\n"
                "Use this installation as the source?",
            )
            if use:
                return existing
        while True:
            chosen = _pick_directory(
                self.root,
                "Select the MetaTrader 5 installation folder (contains terminal64.exe)",
            )
            if not chosen:  # file dialog closed -> back to the yes/no above
                if existing is not None:
                    use = _yes_no(
                        self.root,
                        "MetaTrader 5 found",
                        f"An MT5 installation was found at:\n\n  {existing}\n\n"
                        "Use this installation as the source?",
                    )
                    if use:
                        return existing
                return None
            if not msetup.is_valid_source(chosen):
                _error(
                    self.root,
                    "Invalid folder",
                    "This folder does not contain terminal64.exe.\n\n"
                    "Select the folder where MetaTrader 5 is installed.",
                )
                continue
            return Path(chosen)

    def _download_flow(self) -> Path | None:
        """Download + auto-launch the installer, then auto-detect the install folder."""
        want = _yes_no(
            self.root,
            "Download MetaTrader 5",
            "Do you want desk to download the MT5 installer for you?\n\n"
            "  Yes  ->  we download it and start the installer.\n"
            "  No   ->  download it yourself and point us to the folder.",
        )
        if want is False:
            return self._ask_existing()
        if want is None:
            return None

        dest = Path.home() / "Downloads" / "mt5setup.exe"
        progress = _ProgressDialog(self.root, "Downloading MT5", "Contacting the MetaQuotes CDN...")

        def work(result: dict[str, object], on_progress) -> None:
            msetup.download_mt5_setup(dest, on_progress=on_progress)
            result["ok"] = True

        result = self._run_async(progress, work)

        if not result.get("ok", False):
            _error(
                self.root,
                "Download failed",
                f"The MT5 installer could not be downloaded:\n\n"
                f"{result.get('error')}\n\n"
                "Download it yourself from https://www.metatrader5.com/en/download\n"
                "and then point us to the installed folder.",
            )
            return self._ask_existing()

        # Auto-launch the installer — the user only clicks through the wizard.
        try:
            msetup.launch_installer(dest)
        except Exception as exc:  # noqa: BLE001
            _error(
                self.root,
                "Could not start installer",
                f"Desk downloaded the installer but could not start it:\n\n"
                f"{exc}\n\n"
                f"Run it yourself from:\n  {dest}",
            )
            return self._ask_existing()

        # Wait (with a progress bar) for the install to appear on disk.
        _info(
            self.root,
            "Installer started",
            "The MetaTrader 5 installer should now be open.\n\n"
            "Click through the installer wizard (Next, Next, Finish).\n\n"
            "When you're done, desk will find the installed folder automatically.",
        )

        wait = _ProgressDialog(
            self.root,
            "Waiting for installation",
            "Follow the installer wizard...",
        )

        def work_wait(result: dict[str, object], on_progress) -> None:
            src = msetup.wait_for_mt5_source(timeout_s=900.0, on_poll=on_progress)
            if src is not None:
                result["ok"] = True
                result["source"] = src
            else:
                result["ok"] = False

        result = self._run_async(wait, work_wait)

        if result.get("ok") and isinstance(result.get("source"), Path):
            return result["source"]

        _error(
            self.root,
            "MT5 not found",
            "Desk waited but could not find the installed MetaTrader 5 folder.\n\n"
            "It may have been installed to a custom location.\n"
            "Point us to the folder manually.",
        )
        return self._ask_existing()

    def _accept_location(self, base: Path) -> bool:
        """Persist the choice after preflight. Returns False to loop back."""
        issues = msetup.preflight(base)
        for issue in issues:
            self.log.write(
                "WARN" if not issue.blocking else "ERROR", f"{issue.code}: {issue.message}"
            )
        blocking = [issue for issue in issues if issue.blocking]
        if blocking:
            _error(
                self.root,
                "Location not ready",
                "This folder cannot be used yet:\n\n"
                + "\n\n".join(f"- {issue.message}" for issue in blocking)
                + "\n\nPick another folder or fix the problem and retry.",
            )
            return False
        warnings = [issue.message for issue in issues if not issue.blocking]
        if warnings:
            _info(self.root, "Heads-up", "\n\n".join(warnings))
        msetup.set_mt5_home(base)
        self.log.info(f"mt5_home = {base}")
        return True

    def _choose_location(self) -> Path | None:
        """Step 1 — ask where the MT5 terminals live; persist the choice."""
        current = msetup.mt5_home()
        drives = [f"{d}:\\" for d in "CDEFG" if os.path.exists(f"{d}:\\")]
        options = "\n".join(f"    {d}" for d in drives)

        while True:
            body = (
                "Where do you want to install the MT5 terminals?\n\n"
                f"Available drives:\n{options}\n\n"
                f"Suggested location:\n    {current}"
            )
            ans = _dialog(
                self.root,
                "Choose location",
                body,
                buttons=("Pick a folder...", "Use suggested"),
                accent=_ACCENT,
                cancel_index=None,  # closing the dialog cancels the setup
            )
            if ans is None:
                return None
            if ans == "Use suggested":
                if self._accept_location(current):
                    return current
                continue
            # "Pick a folder..."
            chosen = _pick_directory(self.root, "Choose the folder for the MT5 terminals")
            if not chosen:
                continue  # explorer closed -> loop back to the choice, don't abort
            base = Path(chosen)
            if self._accept_location(base):
                return base

    def _check_dependencies(self) -> bool:
        """Step 2 — ensure the toolchain, AUTO-INSTALLING uv if missing."""
        deps = msetup.check_dependencies()
        for name in ("python", "uv", "git", "node", "mt5_python_package"):
            info = deps.get(name, {})
            self.log.info(
                f"dependency {name}: ok={info.get('ok')} "
                f"{info.get('version') or info.get('path') or ''}".strip()
            )

        def line(name: str) -> str:
            info = deps.get(name, {})
            ok = info.get("ok", False)
            detail = info.get("version") or info.get("path") or ""
            mark = "OK " if ok else "MISSING"
            return f"    [{mark}] {name:<22} {detail}"

        _info(
            self.root,
            "Toolchain check",
            "Checking your system:\n\n"
            + "\n".join(line(n) for n in ("python", "uv", "git", "node"))
            + "\n\nMissing tools will be installed automatically.",
        )

        if not deps.get("uv", {}).get("ok"):
            install = _yes_no(
                self.root,
                "Install uv",
                "The package manager `uv` is missing.\n\n"
                "Desk can install it automatically now.\n\n"
                "Continue?",
            )
            if install is False or install is None:
                return False
            progress = _BusyDialog(self.root, "Installing uv", "Installing...")

            def work_install(result: dict[str, object], on_progress) -> None:
                msetup.ensure_uv()
                result["ok"] = True

            result = self._run_async(progress, work_install)

            if not result.get("ok", False):
                _error(
                    self.root,
                    "Installation failed",
                    f"uv could not be installed automatically:\n\n"
                    f"{result.get('error')}\n\n"
                    "Install uv manually from https://docs.astral.sh/uv/#installation\n"
                    "and restart the setup.",
                )
                return False

        progress = _BusyDialog(self.root, "Installing dependencies", "Running `uv sync`...")

        def work_sync(result: dict[str, object], on_progress) -> None:
            code_root = Path(__file__).resolve().parents[1]
            code = msetup.sync_project(code_root)
            result["ok"] = code == 0
            result["code"] = code

        result = self._run_async(progress, work_sync)

        if not result.get("ok", False):
            _error(
                self.root,
                "Dependency installation failed",
                f"`uv sync` returned an error:\n\n  {result.get('error', result.get('code'))}\n\n"
                "Try manually: `uv sync` in desk/code.",
            )
            return False

        # UI deps: resolve Node (vendoring a local copy into desk/vendors/node when it
        # is not on PATH), then `npm ci` the renderer. Idempotent on re-run (update).
        progress_ui = _BusyDialog(self.root, "Installing UI dependencies", "Node + npm ci...")

        def work_ui(result: dict[str, object], on_progress) -> None:
            node = msetup.ensure_node()
            self.log.info(f"node: {node}")
            msetup.sync_ui_deps(node, log=self.log.info, force=self.force_deps)
            result["ok"] = True

        result_ui = self._run_async(progress_ui, work_ui)
        if not result_ui.get("ok", False):
            _error(
                self.root,
                "UI dependency installation failed",
                f"`npm ci` could not complete:\n\n{result_ui.get('error')}\n\n"
                "If the cockpit or a vite dev-server is open, close it and retry.\n"
                f"Log: {self.log.path}",
            )
            return False

        _info(self.root, "Done", "All dependencies are installed.")
        return True

    def _welcome(self, state: msetup.InstallState, mode: str) -> bool:
        """Show what is already installed; decide whether to force a refresh."""
        lines = "\n".join(
            [
                f"Platform deps : {'installed' if state.venv_python else 'missing'}",
                f"UI deps       : {'installed' if state.ui_node_modules else 'missing'}",
                f"Electron      : {'installed' if state.electron_binary else 'missing'}",
                f"MT5 terminals : {state.terminals_present}/{state.terminals_total}",
                f"Credentials   : {'configured' if state.credentials else 'not set (paper only)'}",
            ]
        )
        if mode == "ready":
            ans = _dialog(
                self.root,
                "Desk is already installed",
                f"{lines}\n\nEverything looks installed. Re-run the dependency update "
                "anyway? (Terminals are never overwritten.)",
                buttons=("No, keep as is", "Yes, update deps"),
                accent=_ACCENT,
                cancel_index=0,
            )
            if ans is None:
                return False
            self.force_deps = ans == "Yes, update deps"
            self.log.info(f"mode=ready force_deps={self.force_deps}")
            return True

        if mode == "repair":
            lead = "Some pieces are missing. Desk will repair only what is missing."
        else:
            lead = "Welcome. Desk will install everything it needs."
        _info(self.root, "Desk setup", f"{lines}\n\n{lead}")
        self.log.info(f"mode={mode}")
        return True

    def _run(self) -> None:
        self.log.info("=== setup start ===")
        state = msetup.detect_state()
        if not self._welcome(state, msetup.suggest_mode(state)):
            _info(self.root, "Setup cancelled", "Nothing was changed.")
            return

        # Step 1 — location
        base = self._choose_location()
        if base is None:
            _info(self.root, "Setup cancelled", "No location chosen. Setup stopped.")
            return

        # Step 2 — dependencies
        if not self._check_dependencies():
            return

        # Step 3 — terminals
        targets = msetup.canonical_targets()
        missing = msetup.missing_targets()

        if not missing:
            self.log.info("all 8 terminals already present")
            _info(
                self.root,
                "MT5 terminals",
                "All 8 MT5 terminals are already present. Nothing to do!",
            )
            self._finish(base)
            return

        _info(
            self.root,
            "MT5 terminals",
            f"Desk uses 8 separate MetaTrader 5 terminals (one per account)\n"
            f"in:\n    {base}\n\n"
            f"{len(missing)} of {len(targets)} are missing.\n"
            "To create them, we clone one existing MT5 installation.",
        )

        has = _yes_no(
            self.root,
            "MetaTrader 5 present?",
            "Do you already have a MetaTrader 5 installation on this computer?\n\n"
            "  Yes  ->  point us to the installation folder.\n"
            "  No   ->  we can download the installer for you.",
        )
        if has is None:
            return
        self.source = self._ask_existing() if has else self._download_flow()

        if self.source is None:
            _info(self.root, "Setup cancelled", "No source selected. Setup stopped.")
            return
        self.log.info(f"MT5 source = {self.source}")

        # Re-check with the actual source (running terminals, source-in-target).
        issues = msetup.preflight(base, source=self.source)
        blocking = [issue for issue in issues if issue.blocking]
        for issue in issues:
            self.log.write(
                "WARN" if not issue.blocking else "ERROR", f"{issue.code}: {issue.message}"
            )
        if blocking:
            _error(
                self.root,
                "Cannot clone right now",
                "\n\n".join(f"- {issue.message}" for issue in blocking)
                + f"\n\nFix the problem and run setup again.\nLog: {self.log.path}",
            )
            return

        progress = _ProgressDialog(self.root, "Cloning terminals", "Cloning...")

        def work_clone(result: dict[str, object], on_progress) -> None:
            def report(done: int, total: int, target: msetup.TerminalTarget) -> bool:
                self.log.info(f"clone {done}/{total} -> {target.account_id}")
                on_progress(done, total)
                return not progress.cancelled

            msetup.clone_all(self.source, on_progress=report)
            result["ok"] = True

        result = self._run_async(progress, work_clone)

        if not result.get("ok", False):
            message = str(result.get("error") or "")
            if "cancelled" in message.lower():
                _info(
                    self.root,
                    "Cloning cancelled",
                    "Stopped before touching the remaining terminals.\n\n"
                    f"Already cloned: {len(msetup.canonical_targets()) - len(msetup.missing_targets())}"
                    f" of {len(msetup.canonical_targets())}.\n"
                    "Run setup again to finish.",
                )
                return
            _error(
                self.root,
                "Cloning failed",
                f"Cloning failed:\n\n{message}\n\nLog: {self.log.path}",
            )
            return

        still_missing = msetup.missing_targets()
        if still_missing:
            self.log.error(f"{len(still_missing)} terminals still missing after cloning")
            _error(
                self.root,
                "Verification failed",
                f"After cloning, {len(still_missing)} terminals are still missing:\n"
                + "\n".join(f"  - {t.account_id}: {t.folder}" for t in still_missing),
            )
            return

        self._finish(base)

    def _run_autotrading(self) -> None:
        """Enable AutoTrading on the demo accounts, unattended, with per-account status."""
        accounts = [account for account in msetup.ACCOUNT_IDS if account.startswith("ic_demo")]
        proceed = _yes_no(
            self.root,
            "Enable AutoTrading?",
            "Desk will click through each demo terminal to turn AutoTrading on.\n\n"
            "The terminals must be open and logged in already.\n"
            "This can take a minute per account.",
        )
        if not proceed:
            return

        progress = _BusyDialog(
            self.root, "Enabling AutoTrading", "Working through the terminals..."
        )

        def work(result: dict[str, object], on_progress) -> None:
            result["results"] = msetup.enable_autotrading(accounts, log=self.log.info)
            result["ok"] = True

        result = self._run_async(progress, work)
        if not result.get("ok", False):
            _error(
                self.root,
                "AutoTrading failed",
                f"{result.get('error')}\n\nLog: {self.log.path}",
            )
            return

        rows = result.get("results") or []
        lines = "\n".join(
            f"  [{'OK  ' if row.ok else 'FAIL'}] {row.account_id}  {row.detail}".rstrip()
            for row in rows
        )
        failed = [row.account_id for row in rows if not row.ok]
        tail = (
            "\n\nFailed ones: " + ", ".join(failed) + "\nRe-open those terminals and retry."
            if failed
            else "\n\nAll demo terminals have AutoTrading enabled."
        )
        _info(self.root, "AutoTrading", lines + tail)

    def _start_platform(self) -> None:
        try:
            brain = msetup.launch_platform()
            if brain == "operator":
                detail = "Full mode (paper + demo/live).\nThe cockpit window will open shortly.\n"
            else:
                detail = (
                    "Paper mode (no credentials yet, so no real orders).\n"
                    "The cockpit window will open shortly.\n\n"
                    "To enable demo/live trading later: cockpit -> Management -> Credentials.\n"
                )
            _info(
                self.root,
                "Starting desk",
                "The desk platform is starting in the background.\n\n"
                f"{detail}"
                "The brain keeps running even if you close the cockpit.\n\n"
                "The bundled strategies are registered automatically at brain start, so\n"
                "the Strategy Manager tab will list them.\n\n"
                f"Setup log: {self.log.path}",
            )
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"launch_platform failed: {exc}")
            _error(
                self.root,
                "Could not start desk",
                f"Desk could not be started automatically:\n\n{exc}\n\n"
                "Start it manually with:\n"
                "    powershell -ExecutionPolicy Bypass -File desk\\code\\scripts\\run_ui.ps1 -Brain operator\n\n"
                f"Log: {self.log.path}",
            )

    def _diagnostics(self) -> None:
        ans = _dialog(
            self.root,
            "Finished",
            "Desk setup is complete.\n\n"
            f"Log file:\n    {self.log.path}\n\n"
            "If something went wrong, 'Copy diagnostics' puts the last lines on your\n"
            "clipboard so you can paste them in a message.",
            buttons=("Close", "Copy diagnostics"),
            accent=_ACCENT,
            cancel_index=0,
        )
        if ans == "Copy diagnostics":
            self.root.clipboard_clear()
            self.root.clipboard_append(self.log.dump())
            _info(self.root, "Copied", "The setup log tail is on your clipboard.")

    def _finish(self, base: Path) -> None:
        """Clear, non-abrupt end: show what was done and what (optionally) comes next.

        Credentials live in the cockpit (Management -> Credentials) so there is exactly
        one credentials UI. AutoTrading runs here because it is pure terminal setup.
        """
        state = msetup.detect_state(home=base)
        self.log.info(
            f"finish terminals={state.terminals_present}/{state.terminals_total} "
            f"electron={state.electron_binary}"
        )
        _info(
            self.root,
            "Setup complete",
            "Desk is ready!\n\n"
            f"  MT5 terminals :  {state.terminals_present}/{state.terminals_total} installed in\n"
            f"                   {base}\n"
            f"  Dependencies  :  installed\n"
            f"  Strategies    :  registered at brain start\n\n"
            "Credentials are optional (paper trading works without them) and are set in\n"
            "the cockpit: Management -> Credentials.\n\n"
            f"Log: {self.log.path}",
        )

        while True:
            ans = _dialog(
                self.root,
                "What's next?",
                "  Enable AutoTrading  ->  click through the demo terminals (needs them open).\n"
                "  Start the platform  ->  brain + cockpit in the background.\n"
                "  Finish              ->  stop here; start desk later whenever you want.",
                buttons=("Enable AutoTrading", "Start the platform", "Finish"),
                accent=_ACCENT,
                cancel_index=2,  # closing the window == "Finish"
            )
            if ans is None or ans == "Finish":
                break
            if ans == "Enable AutoTrading":
                self._run_autotrading()
                continue
            if ans == "Start the platform":
                self._start_platform()
                break

        self.log.info("=== setup done ===")
        self._diagnostics()


class _ProgressDialog:
    """A small modal progress window driven from a worker thread via root.after.

    `cancelled` is a plain flag (safe to read from the worker thread); the worker
    checks it between steps so a cancel never interrupts a copy mid-file.
    """

    def __init__(self, root: tk.Tk, title: str, label: str, *, cancellable: bool = True) -> None:
        self.cancelled = False
        self.window = tk.Toplevel(root)
        self.window.title(title)
        self.window.resizable(False, False)
        self.window.transient(root)
        self.window.grab_set()
        frame = ttk.Frame(self.window, padding=20)
        frame.pack(fill="both", expand=True)
        self.label = ttk.Label(frame, text=label, font=("Segoe UI", 10))
        self.label.pack(pady=(0, 10))
        self.bar = ttk.Progressbar(frame, mode="determinate", length=280)
        self.bar.pack()
        self._total = 0
        self.cancel_btn = None
        if cancellable:
            self.cancel_btn = ttk.Button(frame, text="Cancel", command=self._cancel)
            self.cancel_btn.pack(pady=(10, 0))
        _center(self.window)

    def _cancel(self) -> None:
        self.cancelled = True
        self.label.configure(text="Cancelling after the current step...")
        if self.cancel_btn is not None:
            self.cancel_btn.state(["disabled"])

    def update(self, done: int, total: int) -> None:
        if self.cancelled:
            return
        if total:
            self.bar.configure(maximum=total)
        self.bar.configure(value=done)
        self._total = total
        if total and done >= total:
            self.label.configure(text="Done - finishing up...")
        self.window.update_idletasks()

    def close(self) -> None:
        self.window.destroy()


class _BusyDialog:
    """A modal indeterminate progress window for steps without a known byte total."""

    def __init__(self, root: tk.Tk, title: str, label: str) -> None:
        self.window = tk.Toplevel(root)
        self.window.title(title)
        self.window.resizable(False, False)
        self.window.transient(root)
        self.window.grab_set()
        frame = ttk.Frame(self.window, padding=20)
        frame.pack(fill="both", expand=True)
        self.label = ttk.Label(frame, text=label, font=("Segoe UI", 10))
        self.label.pack(pady=(0, 10))
        self.bar = ttk.Progressbar(frame, mode="indeterminate", length=280)
        self.bar.pack()
        self.bar.start(12)
        _center(self.window)

    def close(self) -> None:
        self.bar.stop()
        self.window.destroy()


def main() -> int:
    if tk is None:
        print("tkinter is not available. This script needs a desktop session.", file=sys.stderr)
        return 1
    root = tk.Tk()
    # Do NOT withdraw the root: a Toplevel whose parent is withdrawn can fail to
    # map on Windows (grab_set on an unmapped window) — the wizard would hang with
    # no visible popup. Instead keep a small, clean base window visible; the
    # dialogs float above it.
    root.title("Desk Setup")
    root.configure(bg=_BG)
    root.geometry("360x140")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(
        frame,
        text="Desk Platform Setup",
        font=("Segoe UI", 13, "bold"),
        foreground=_ACCENT,
        background=_BG,
    ).pack(anchor="w")
    ttk.Label(
        frame,
        text="Follow the dialog windows to complete the setup.",
        font=("Segoe UI", 9),
        foreground=_TEXT,
        background=_BG,
    ).pack(anchor="w", pady=(6, 0))
    root.update_idletasks()
    _center(root)
    try:
        _SetupWindow(root)._run()
    finally:
        root.destroy()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
