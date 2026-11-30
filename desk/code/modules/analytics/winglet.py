"""AnalyticsWinglet — bus interface for read-only metric queries.

Phase 6a + 6c.2 scope: request/response over bus.
  - 6a: equity_curve / daily_pnl / instance_performance (per-account metrics)
  - 6c.2: strategies_list / accounts_list / instances_list (UI catalogs)

Per BUS_TOPICS.md / bus/rpc.py (canonical contract):
  - SUBSCRIBES `analytics.request.<query>`
  - PUBLISHES `analytics.request.<query>.response` with
    `{ok, result | error, correlation_id, applied_at}`

The shared FindingsStore + ApprovedStrategyRegistry are NOT exposed
over bus here — UI uses them via direct DB read (or via separate
findings.<event> topic published by writer modules, which exists).
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime
from datetime import date as date_cls

from sqlalchemy import desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_BAD_REQUEST,
    ERR_INTERNAL,
    error_payload,
    is_reply_topic,
    ok_payload,
    reply_topic,
)
from db.models import Account, Instance, InstanceOverride, Strategy
from db.models.journals import Trade
from winglets.base import BaseWinglet

from .queries import (
    account_health,
    daily_pnl,
    equity_curve,
    instance_correlations,
    instance_performance,
    instance_stats,
    open_risk_usd,
)

_log = logging.getLogger(__name__)

SUPPORTED_QUERIES = (
    "equity_curve",
    "daily_pnl",
    "instance_performance",
    "account_health",
    "open_risk",
    "compliance_caps",
    "strategies_list",
    "strategies_problems",
    "accounts_list",
    "instances_list",
    "trades_for_account",
    "strategy_stats",
    "instance_stats",
    "instance_correlations",
)

# R-multiple dollarization anchor — 1% of $100,000 account = $1000 per R.
# Per Stijn's decision 2026-05-13: paper is statistics-only, NOT a simulated
# account with balance. Strategy stats report in R-multiples (account-size
# invariant) and dollarize via × $1000.
R_ANCHOR_USD: float = 1000.0


class AnalyticsWinglet(BaseWinglet):
    """One winglet — serves read-only metric queries from analytics + journals DBs."""

    name = "analytics-module"

    def __init__(
        self,
        *,
        analytics_engine: Engine,
        journals_engine: Engine,
        platform_engine: Engine | None = None,
        compliance_rules=None,  # noqa: ANN001 — ComplianceRules; loose to avoid import cycle
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.analytics_engine = analytics_engine
        self.platform_engine = platform_engine
        self.journals_engine = journals_engine
        # Phase 10 FIX#2: the active compliance profile, so the UI can show the
        # REAL enforced caps (daily/total DD thresholds, open-risk cap) — not a
        # display approximation.
        self.compliance_rules = compliance_rules

    async def on_start(self) -> None:
        await self.subscribe("analytics.request.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        # Canonical topic: analytics.request.<query>  (reply: ...response)
        parts = envelope.topic.split(".")
        if len(parts) < 3 or parts[0] != "analytics" or parts[1] != "request":
            return
        if is_reply_topic(envelope.topic):
            return  # our own reply (analytics.request.** also matches ...response)
        if len(parts) > 3:
            _log.warning(
                "legacy analytics query topic ignored (drop the correlation id from the topic): %s",
                envelope.topic,
            )
            return
        query = parts[2]
        correlation_id = envelope.correlation_id

        if query not in SUPPORTED_QUERIES:
            await self._respond_error(
                query, correlation_id, ERR_BAD_REQUEST, f"unsupported query: {query!r}"
            )
            return

        try:
            if query == "equity_curve":
                result = self._equity_curve(envelope.payload)
            elif query == "daily_pnl":
                result = self._daily_pnl(envelope.payload)
            elif query == "instance_performance":
                result = self._instance_performance(envelope.payload)
            elif query == "account_health":
                result = self._account_health(envelope.payload)
            elif query == "open_risk":
                result = self._open_risk(envelope.payload)
            elif query == "compliance_caps":
                result = self._compliance_caps()
            elif query == "strategies_list":
                result = self._strategies_list()
            elif query == "strategies_problems":
                result = self._strategies_problems()
            elif query == "accounts_list":
                result = self._accounts_list()
            elif query == "instances_list":
                result = self._instances_list()
            elif query == "trades_for_account":
                result = self._trades_for_account(envelope.payload)
            elif query == "strategy_stats":
                result = self._strategy_stats(envelope.payload)
            elif query == "instance_stats":
                result = self._instance_stats(envelope.payload)
            elif query == "instance_correlations":
                result = self._instance_correlations(envelope.payload)
            else:  # pragma: no cover — SUPPORTED_QUERIES already filtered
                result = None
        except KeyError as e:
            # A missing required field is a caller mistake, not an internal error.
            _log.info("analytics query %s missing field: %s", query, e)
            await self._respond_error(
                query, correlation_id, ERR_BAD_REQUEST, f"missing required field: {e}"
            )
            return
        except (TypeError, ValueError) as e:
            await self._respond_error(query, correlation_id, ERR_BAD_REQUEST, str(e))
            return
        except Exception as e:  # noqa: BLE001
            _log.warning("analytics query %s failed: %s", query, e)
            await self._respond_error(query, correlation_id, ERR_INTERNAL, str(e))
            return

        await self._respond_ok(query, correlation_id, result)

    # ---------- Query implementations ----------

    def _equity_curve(self, payload: dict) -> list[dict]:
        points = equity_curve(
            self.analytics_engine,
            account_id=payload["account_id"],
            start=_parse_dt(payload.get("start")),
            end=_parse_dt(payload.get("end")),
            # Clamp: SQLite treats a negative LIMIT as "no limit" (audit M2).
            limit=max(1, min(int(payload.get("limit", 5000) or 5000), 5000)),
        )
        return [{**asdict(p), "ts_utc": _utc_iso(p.ts_utc)} for p in points]

    def _daily_pnl(self, payload: dict) -> list[dict]:
        rows = daily_pnl(
            self.analytics_engine,
            account_id=payload["account_id"],
            start_date=_parse_date(payload.get("start_date")),
            end_date=_parse_date(payload.get("end_date")),
        )
        return [{**asdict(r), "date": r.date.isoformat()} for r in rows]

    def _instance_performance(self, payload: dict) -> dict:
        perf = instance_performance(self.journals_engine, instance_id=payload["instance_id"])
        return asdict(perf)

    def _account_health(self, payload: dict) -> dict | None:
        """Latest persisted snapshot for one account (DD-today/total, equity, peak,
        open positions). Returns None when no snapshot exists yet."""
        health = account_health(self.analytics_engine, account_id=payload["account_id"])
        if health is None:
            return None
        return {**asdict(health), "ts_utc": _utc_iso(health.ts_utc)}

    def _open_risk(self, payload: dict) -> dict:
        """Sum of locked-at-entry risk across OPEN trades on one account (USD)."""
        account_id = payload["account_id"]
        return {
            "account_id": account_id,
            "open_risk_usd": open_risk_usd(self.journals_engine, account_id=account_id),
        }

    def _compliance_caps(self) -> dict | None:
        """The active profile's REAL enforced limits, so the cockpit shows true
        headroom (not the display budget). risk_base is the fixed sizing notional;
        open-risk budget USD = max_open_risk_pct/100 × risk_base."""
        r = self.compliance_rules
        if r is None:
            return None
        from modules.risk import DEFAULT_RISK_BASE_USD

        return {
            "profile": r.name,
            "daily_dd_threshold_pct": r.effective_daily_dd_pct(),
            "total_dd_threshold_pct": r.effective_total_dd_pct(),
            "total_dd_anchor": r.total_dd_anchor,
            "max_open_risk_pct": r.max_open_risk_pct,
            "risk_base_usd": DEFAULT_RISK_BASE_USD,
        }

    def _strategies_list(self) -> list[dict]:
        if self.platform_engine is None:
            return []
        from pathlib import Path

        from modules.strategy_harness import TemplateLoader

        loader = TemplateLoader()
        with Session(self.platform_engine) as s:
            rows = s.execute(select(Strategy)).scalars().all()
        out: list[dict] = []
        for r in rows:
            # Expose the template's bucket-B overrideable knobs (+ defaults) so the UI
            # spawn-form can offer config variations (entry_fib / ob_mode / ...) to attach.
            # `_`-prefixed keys are comments. Best-effort: a missing/bad template → {}.
            bucket_b: dict = {}
            variants: dict = {}
            baseline: dict = {}
            try:
                loaded = loader.load(Path(r.template_path))
                bucket_b = {
                    k: v
                    for k, v in loaded.default_config.bucket_b_overrideable.items()
                    if not k.startswith("_")
                }
                # Named config-variant presets (V10/V11/...) → the UI "Variant" dropdown.
                variants = dict(loaded.module_json.variants)
                # Research baseline (module.json `validation` block) → the Analytics
                # tab's REFERENCE numbers (baseline_per_mo_pct / total_r / win_rate /
                # n_trades / variant). Descriptive only — never a pass/fail gate.
                if loaded.module_json.validation is not None:
                    baseline = loaded.module_json.validation.model_dump()
            except Exception:  # noqa: BLE001
                bucket_b = {}
                variants = {}
                baseline = {}
            out.append(
                {
                    "strategy_id": r.strategy_id,
                    "name": r.name,
                    "magic_base": r.magic_base,
                    "template_version": r.template_version,
                    "status": r.status,
                    "enabled": r.enabled,
                    "bucket_b": bucket_b,
                    "variants": variants,
                    "baseline": baseline,
                }
            )
        return out

    def _accounts_list(self) -> list[dict]:
        if self.platform_engine is None:
            return []
        with Session(self.platform_engine) as s:
            rows = s.execute(select(Account)).scalars().all()
        return [
            {
                "account_id": r.account_id,
                "broker": r.broker,
                "account_type": r.account_type,
                "status": r.status,
                "daily_dd_budget_pct": r.daily_dd_budget_pct,
                "initial_balance_usd": r.initial_balance_usd,
            }
            for r in rows
        ]

    def _instances_list(self) -> list[dict]:
        if self.platform_engine is None:
            return []
        with Session(self.platform_engine) as s:
            rows = s.execute(select(Instance)).scalars().all()
            # 10.G: surface the per-instance risk_per_trade_pct override (the
            # editable sizing knob) so the config UI can display + edit it.
            risk_rows = (
                s.execute(
                    select(InstanceOverride).where(
                        InstanceOverride.param_key == "risk_per_trade_pct"
                    )
                )
                .scalars()
                .all()
            )
            risk_by_instance = {o.instance_id: o.param_value.get("v") for o in risk_rows}
        return [
            {
                "instance_id": r.instance_id,
                "strategy_id": r.strategy_id,
                "account_id": r.account_id,
                "run_tag": r.run_tag,
                "instance_path": r.instance_path,
                "status": r.status,
                "risk_per_trade_pct": risk_by_instance.get(r.instance_id),
            }
            for r in rows
        ]

    def _strategies_problems(self) -> dict:
        """Why a strategy template is missing from the cockpit.

        Scans the strategies folder *now* instead of reading a boot-time snapshot: if
        the author fixes their `default_config.json`, the warning disappears on the
        next refresh instead of lying until the next restart.
        """
        from modules.strategy_harness.bundled import scan_templates

        return scan_templates().to_dict()

    def _trades_for_account(self, payload: dict) -> list[dict]:
        """Paginated trades for one account, newest first.

        Payload: {account_id: str, limit?: int=50, offset?: int=0}.
        """
        account_id = payload.get("account_id")
        if not account_id:
            raise ValueError("account_id required")
        limit = max(1, min(int(payload.get("limit", 50)), 500))
        offset = max(0, int(payload.get("offset", 0)))

        with Session(self.journals_engine) as s:
            rows = (
                s.execute(
                    select(Trade)
                    .where(Trade.account_id == account_id)
                    .order_by(desc(Trade.entry_time))
                    .limit(limit)
                    .offset(offset)
                )
                .scalars()
                .all()
            )
        return [
            {
                "trade_id": r.trade_id,
                "instance_id": r.instance_id,
                "account_id": r.account_id,
                "account_type": r.account_type,
                "instrument": r.instrument,
                "direction": r.direction,
                "entry_time": _utc_iso(r.entry_time) if r.entry_time else None,
                "entry_price": r.entry_price,
                "entry_size_lots": r.entry_size_lots,
                "stop_price": r.stop_price,
                "target_price": r.target_price,
                "risk_at_entry_usd": r.risk_at_entry_usd,
                "rr_at_entry": r.rr_at_entry,
                "exit_time": _utc_iso(r.exit_time) if r.exit_time else None,
                "exit_price": r.exit_price,
                "exit_reason": r.exit_reason,
                "r_multiple": r.r_multiple,
                "pnl_usd": r.pnl_usd,
                "status": r.status,
            }
            for r in rows
        ]

    def _strategy_stats(self, payload: dict) -> list[dict]:
        """Per-strategy aggregates over closed Trades for paper instances.

        Paper environment is statistics-only (no account balance). Returns
        R-multiple based metrics that are account-size invariant, plus a
        dollarized P&L via R_ANCHOR_USD (= 1% of $100k = $1000 per R).

        Payload params (all optional):
          - strategy_id: str — filter to one strategy; omit for all
          - account_type: str — default "paper"; can pass "demo" / "live" too
          - include_open: bool — default False (closed-trade stats only)

        Returns list of dicts, one per strategy_id, sorted by strategy_id:
          {
            strategy_id, account_type, trade_count, win_count, loss_count,
            win_rate (0-1), avg_r, cum_r, normalized_pnl_usd (=cum_r*$1000),
            best_r, worst_r,
          }
        """
        account_type = str(payload.get("account_type", "paper"))
        only_strategy = payload.get("strategy_id")
        include_open = bool(payload.get("include_open", False))

        with Session(self.journals_engine) as s:
            stmt = select(Trade).where(Trade.account_type == account_type)
            if not include_open:
                stmt = stmt.where(Trade.status == "closed")
            rows = s.execute(stmt).scalars().all()

        # Bucket by strategy_id (parsed from instance_id =
        # "<strategy_id>.<magic>.<account_id>.<run_tag>"). Magic is the
        # second segment so strategy_id = parts[0] (covers strategy_ids
        # without dots — current convention).
        buckets: dict[str, list[Trade]] = {}
        for t in rows:
            parts = t.instance_id.split(".")
            sid = parts[0] if parts else "unknown"
            if only_strategy is not None and sid != only_strategy:
                continue
            buckets.setdefault(sid, []).append(t)

        out: list[dict] = []
        for sid in sorted(buckets.keys()):
            trades = buckets[sid]
            r_values = [t.r_multiple for t in trades if t.r_multiple is not None]
            wins = [r for r in r_values if r > 0]
            losses = [r for r in r_values if r <= 0]
            cum_r = sum(r_values) if r_values else 0.0
            avg_r = (cum_r / len(r_values)) if r_values else 0.0
            win_rate = (len(wins) / len(r_values)) if r_values else 0.0
            out.append(
                {
                    "strategy_id": sid,
                    "account_type": account_type,
                    "trade_count": len(trades),
                    "win_count": len(wins),
                    "loss_count": len(losses),
                    "win_rate": win_rate,
                    "avg_r": avg_r,
                    "cum_r": cum_r,
                    "normalized_pnl_usd": cum_r * R_ANCHOR_USD,
                    "best_r": max(r_values) if r_values else 0.0,
                    "worst_r": min(r_values) if r_values else 0.0,
                }
            )
        return out

    def _instance_stats(self, payload: dict) -> list[dict]:
        """Per-instance scorecard rows for ONE account_type — the Analytics tab.

        Payload params (all optional):
          - account_type: str — default "paper"; pass "demo" / "live" too.
          - include_open: bool — default False (closed-trade stats only).

        Returns one dict per instance (with ≥1 matching trade), R-multiple based
        + dollarized via R_ANCHOR_USD, with ISO first/last trade times so the UI
        can compute R/month "since first trade" against the live clock.
        """
        account_type = str(payload.get("account_type", "paper"))
        include_open = bool(payload.get("include_open", False))
        stats = instance_stats(
            self.journals_engine,
            account_type=account_type,
            include_open=include_open,
        )
        out: list[dict] = []
        for s in stats:
            d = asdict(s)
            d["first_trade_time"] = _utc_iso(s.first_trade_time) if s.first_trade_time else None
            d["last_trade_time"] = _utc_iso(s.last_trade_time) if s.last_trade_time else None
            d["normalized_pnl_usd"] = s.cum_r * R_ANCHOR_USD
            out.append(d)
        return out

    def _instance_correlations(self, payload: dict) -> list[dict]:
        """Pairwise daily-R correlation tiers across instances (V1 E / #11).

        Payload (optional): account_type (default "paper"), min_overlap (default 10).
        """
        account_type = str(payload.get("account_type", "paper"))
        min_overlap = int(payload.get("min_overlap", 10))
        corrs = instance_correlations(
            self.journals_engine, account_type=account_type, min_overlap=min_overlap
        )
        return [asdict(c) for c in corrs]

    async def _respond_ok(self, query: str, correlation_id: str | None, result: object) -> None:
        topic = reply_topic(f"analytics.request.{query}")
        await self.publish(
            topic,
            ok_payload(result, correlation_id=correlation_id),
            correlation_id=correlation_id,
        )

    async def _respond_error(
        self, query: str, correlation_id: str | None, code: str, msg: str
    ) -> None:
        topic = reply_topic(f"analytics.request.{query}")
        await self.publish(
            topic,
            error_payload(code, msg, correlation_id=correlation_id),
            correlation_id=correlation_id,
        )


def _utc_iso(value: datetime) -> str:
    """ISO-8601 with an explicit UTC offset.

    SQLite returns naive datetimes even for `DateTime(timezone=True)`; emitting
    them raw made the Electron renderer parse UTC as local time (audit M3).
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _parse_dt(v) -> datetime | None:  # noqa: ANN001
    """Parse a query bound into the naive-UTC form the SQLite columns store.

    SQLAlchemy's SQLite DATETIME writes the wall clock and drops tzinfo, so an
    offset-bearing bound compared as-is shifted the window by the UTC offset
    (audit M3). Normalise to UTC and drop tzinfo to match what is stored.
    """
    if v is None:
        return None
    dt = v if isinstance(v, datetime) else datetime.fromisoformat(v)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _parse_date(v) -> date_cls | None:  # noqa: ANN001
    if v is None:
        return None
    if isinstance(v, date_cls):
        return v
    return date_cls.fromisoformat(v)
