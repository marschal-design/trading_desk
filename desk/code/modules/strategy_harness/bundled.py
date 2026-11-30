"""Bundled strategy templates — discovery, registration, and why one was rejected.

The cockpit's Strategy Manager reads `platform.db.strategies`, and the orchestrator
resolves spawns through `SpawnConfig.template_dirs`. On a fresh install neither is
populated, so the UI is empty and spawning fails. This module is the single place
that turns the `desk/strategies/` folder into both.

Only folders with a `module.json` are considered. A template that fails validation is
skipped — one broken example must not block the rest — but it is **not** allowed to
disappear: `scan_templates()` returns every rejection with a short reason, which the
analytics winglet serves to the cockpit as `analytics.request.strategies_problems`.
Writing a strategy and seeing nothing is the worst possible first contact.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sqlalchemy.engine import Engine

from .loader import LoadedTemplate, TemplateLoader, TemplateLoaderError

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TemplateProblem:
    """One template folder that did not make it, and why."""

    folder: str
    path: str
    strategy_id: str | None
    reason: str  # short, human: "default_config.json schema invalid: regime_filter — …"
    detail: str  # the raw error, for the log and for bug reports


@dataclass
class TemplateScan:
    """The result of scanning the strategies folder once."""

    root: str
    loaded: dict[str, LoadedTemplate] = field(default_factory=dict)
    problems: list[TemplateProblem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict:
        """Bus payload shape (see BUS_TOPICS.md: analytics.request.strategies_problems)."""
        from db.engines import display_path

        return {
            "root": self.root,
            # What the cockpit shows: relative to the checkout, so no user name leaks
            # into a screenshot. `root` stays absolute for logs and copy/paste.
            "root_display": display_path(self.root),
            "loaded": sorted(self.loaded),
            "problems": [asdict(problem) for problem in self.problems],
        }


def _describe(exc: Exception) -> str:
    """A one-line reason a person can act on.

    A schema failure carries its pydantic errors in `context["errors"]`; quoting the
    first one turns "1 errors" into "regime_filter — Extra inputs are not permitted".
    """
    message = getattr(exc, "message", None) or str(exc)
    errors = (getattr(exc, "context", None) or {}).get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        first = errors[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "?"
        detail = first.get("msg") or first.get("type") or "invalid"
        return f"{message}: {location} — {detail}"
    return message


def strategies_root() -> Path:
    """`<desk>/strategies` (parents[3] from modules/strategy_harness/bundled.py)."""
    return Path(__file__).resolve().parents[3] / "strategies"


def template_folders(root: Path | str | None = None) -> list[Path]:
    base = Path(root) if root is not None else strategies_root()
    if not base.is_dir():
        return []
    return sorted(
        folder
        for folder in base.iterdir()
        if folder.is_dir()
        and not folder.name.startswith("_")
        and (folder / "module.json").is_file()
    )


def scan_templates(
    root: Path | str | None = None,
    *,
    loader: TemplateLoader | None = None,
) -> TemplateScan:
    """Load every template folder once; keep both the good ones and the reasons."""
    base = Path(root) if root is not None else strategies_root()
    template_loader = loader or TemplateLoader()
    scan = TemplateScan(root=str(base))
    for folder in template_folders(base):
        try:
            template = template_loader.load(folder)
        except TemplateLoaderError as exc:
            scan.problems.append(
                TemplateProblem(
                    folder=folder.name,
                    path=str(folder),
                    strategy_id=None,
                    reason=_describe(exc),
                    detail=str(exc),
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001 — one bad example must not block the rest
            scan.problems.append(
                TemplateProblem(
                    folder=folder.name,
                    path=str(folder),
                    strategy_id=None,
                    reason=f"{type(exc).__name__}: {exc}",
                    detail=str(exc),
                )
            )
            continue
        scan.loaded[template.module_json.name] = template
    return scan


def log_problems(scan: TemplateScan) -> None:
    """One warning per rejected template, with the raw detail."""
    for problem in scan.problems:
        _log.warning("bundled template %s rejected: %s", problem.folder, problem.detail)


def load_bundled(
    root: Path | str | None = None,
    *,
    loader: TemplateLoader | None = None,
) -> dict[str, LoadedTemplate]:
    """strategy_id → LoadedTemplate for every valid bundled template."""
    return scan_templates(root, loader=loader).loaded


def template_dirs(root: Path | str | None = None) -> dict[str, Path]:
    """strategy_id → template folder, for `SpawnConfig.template_dirs`.

    Silent about rejections on purpose: it is called next to `ensure_registered` at
    boot, and logging the same problem twice makes a log look worse than it is.
    """
    return {
        strategy_id: template.template_path for strategy_id, template in load_bundled(root).items()
    }


def ensure_registered(
    engine: Engine,
    root: Path | str | None = None,
    *,
    enabled: bool | None = None,
) -> list[str]:
    """Register every bundled template in `platform.db.strategies`.

    Idempotent (upsert by strategy_id). Returns the registered strategy ids so
    callers can log/report what the cockpit will show. `enabled=None` keeps an
    existing row's flag (a restart must not silently re-disable a strategy).
    """
    scan = scan_templates(root)
    log_problems(scan)
    registered: list[str] = []
    for strategy_id, template in scan.loaded.items():
        TemplateLoader.register(template, engine, status="ready", enabled=enabled)
        registered.append(strategy_id)
    return registered


PAPER_ACCOUNT_ID = "paper_1"


def ensure_paper_account(
    engine: Engine,
    *,
    account_id: str = PAPER_ACCOUNT_ID,
    initial_balance_usd: float = 100_000.0,
    daily_dd_budget_pct: float = 5.0,
) -> str:
    """Seed a paper account so a fresh install can spawn something immediately.

    Idempotent: an existing account_id is left untouched (never overwrite a user's
    balance/DD settings).
    """
    from sqlalchemy.orm import Session

    from db.models import Account

    with Session(engine) as session:
        if session.get(Account, account_id) is not None:
            return account_id
        session.add(
            Account(
                account_id=account_id,
                broker="paper",
                account_type="paper",
                status="active",
                daily_dd_budget_pct=daily_dd_budget_pct,
                initial_balance_usd=initial_balance_usd,
            )
        )
        session.commit()
    return account_id
