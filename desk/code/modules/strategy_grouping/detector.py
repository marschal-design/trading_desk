"""StrategyGroupingChecker — runs the 2 MVP detection rules.

Reads from `platform.db` (Instance + Account + Strategy + InstanceOverride).
Writes findings via FindingsStore. Returns structured results so callers
(tests, future bus publisher) can act on them.

Threshold defaults are tuned for a 50-strat target deployment. Adjust
via constructor params if needed.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import Account, Instance, InstanceOverride, Strategy
from modules.analytics import FindingSeverity, FindingsStore

_log = logging.getLogger(__name__)

DEFAULT_SAME_INSTRUMENT_THRESHOLD = 3  # ≥3 instances same instrument same acct = hotspot

SOURCE_MODULE = "strategy-grouping"


@dataclass(frozen=True)
class SameInstrumentFinding:
    account_id: str
    instrument: str
    instance_ids: list[str]


@dataclass(frozen=True)
class DDBudgetExceededFinding:
    account_id: str
    instance_count: int
    sum_risk_per_trade_pct: float
    account_budget_pct: float
    instances: list[str] = field(default_factory=list)


class StrategyGroupingChecker:
    """Runs detection rules on demand. Stateless apart from constructor deps."""

    def __init__(
        self,
        *,
        platform_engine: Engine,
        findings_store: FindingsStore,
        same_instrument_threshold: int = DEFAULT_SAME_INSTRUMENT_THRESHOLD,
    ) -> None:
        self.platform_engine = platform_engine
        self.findings_store = findings_store
        self.threshold = same_instrument_threshold

    # ---------- Public API ----------

    def run_all_checks(self) -> dict[str, list]:
        """Run both detection rules. Returns dict with finding lists per category.

        Side effect: writes one AuditFinding row per finding to FindingsStore.
        """
        same_inst = self.check_same_instrument_concentration()
        dd = self.check_dd_budget_exceeded()
        return {
            "same_instrument_concentration": same_inst,
            "dd_budget_exceeded": dd,
        }

    # ---------- Rule A: same-instrument concentration ----------

    def check_same_instrument_concentration(self) -> list[SameInstrumentFinding]:
        """For each (account_id, instrument), count RUNNING instances.
        Where count >= threshold → emit WARN finding.
        """
        with Session(self.platform_engine) as session:
            running = session.execute(
                select(Instance, Strategy)
                .join(Strategy, Strategy.strategy_id == Instance.strategy_id)
                .where(Instance.status == "running")
            ).all()
        # Resolve instrument from Strategy.module — we don't have it on Strategy
        # row directly. For MVP we use Instance.strategy_id as proxy; future
        # iteration: store primary instrument on Strategy row at registration.
        # The strategy_id's instrument scope is captured in its template's
        # module.json (instruments[]). To avoid loading every template here,
        # we group by (account_id, strategy_id) — strategies with the same
        # template_id on the same account = same instrument by definition.
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for inst, strat in running:
            key = (inst.account_id, strat.strategy_id)
            groups[key].append(inst.instance_id)

        findings: list[SameInstrumentFinding] = []
        for (acct, strat_id), instance_ids in groups.items():
            if len(instance_ids) >= self.threshold:
                finding = SameInstrumentFinding(
                    account_id=acct,
                    instrument=strat_id,
                    instance_ids=sorted(instance_ids),
                )
                self._write_same_instrument_finding(finding)
                findings.append(finding)
        return findings

    # ---------- Rule B: DD-budget exceed ----------

    def check_dd_budget_exceeded(self) -> list[DDBudgetExceededFinding]:
        """For each account, sum the bucket-B `risk_per_trade_pct` value
        from every running instance's overrides; compare against the
        account's `daily_dd_budget_pct`. Exceed → CRITICAL finding.

        Note: bucket-B overrides live in `instance_overrides`. If an
        instance has no override row for `risk_per_trade_pct`, we use a
        conservative default of 0.5 (matches dummy strategy default;
        future: read default from each strategy's default_config.json).
        """
        with Session(self.platform_engine) as session:
            accounts = session.execute(select(Account)).scalars().all()
            instances = (
                session.execute(select(Instance).where(Instance.status == "running"))
                .scalars()
                .all()
            )
            overrides = session.execute(select(InstanceOverride)).scalars().all()

        # Pivot overrides for fast lookup
        risk_per_instance: dict[str, float] = {}
        for ov in overrides:
            if ov.param_key == "risk_per_trade_pct":
                v = ov.param_value
                # Wrapped {"v": x} or bare value
                if isinstance(v, dict) and "v" in v:
                    risk_per_instance[ov.instance_id] = float(v["v"])
                else:
                    try:
                        risk_per_instance[ov.instance_id] = float(v)
                    except (TypeError, ValueError):
                        _log.warning(
                            "Cannot coerce risk_per_trade_pct override for %s: %r",
                            ov.instance_id,
                            v,
                        )

        # Group instances by account
        by_account: dict[str, list[Instance]] = defaultdict(list)
        for inst in instances:
            by_account[inst.account_id].append(inst)

        account_budgets = {a.account_id: a.daily_dd_budget_pct for a in accounts}

        findings: list[DDBudgetExceededFinding] = []
        for acct_id, instance_list in by_account.items():
            budget = account_budgets.get(acct_id)
            if budget is None:
                _log.warning(
                    "Running instances on unknown account %s — skipping DD check",
                    acct_id,
                )
                continue
            total_risk = 0.0
            instance_ids = []
            for inst in instance_list:
                risk = risk_per_instance.get(inst.instance_id, 0.5)  # conservative default
                total_risk += risk
                instance_ids.append(inst.instance_id)
            if total_risk > budget:
                finding = DDBudgetExceededFinding(
                    account_id=acct_id,
                    instance_count=len(instance_list),
                    sum_risk_per_trade_pct=total_risk,
                    account_budget_pct=budget,
                    instances=sorted(instance_ids),
                )
                self._write_dd_budget_finding(finding)
                findings.append(finding)
        return findings

    # ---------- Internals ----------

    def _write_same_instrument_finding(self, finding: SameInstrumentFinding) -> None:
        self.findings_store.write_finding(
            source_module=SOURCE_MODULE,
            severity=FindingSeverity.WARN,
            category="same_instrument_concentration",
            subject_type="account",
            subject_id=finding.account_id,
            message=(
                f"{len(finding.instance_ids)} instances of {finding.instrument} "
                f"running on {finding.account_id} (threshold {self.threshold})"
            ),
            context={
                "instrument": finding.instrument,
                "instance_ids": finding.instance_ids,
                "threshold": self.threshold,
            },
        )

    def _write_dd_budget_finding(self, finding: DDBudgetExceededFinding) -> None:
        self.findings_store.write_finding(
            source_module=SOURCE_MODULE,
            severity=FindingSeverity.CRITICAL,
            category="dd_budget_exceeded",
            subject_type="account",
            subject_id=finding.account_id,
            message=(
                f"Account {finding.account_id}: sum of per-instance "
                f"risk_per_trade_pct = {finding.sum_risk_per_trade_pct:.2f}% "
                f"> daily_dd_budget_pct = {finding.account_budget_pct:.2f}%"
            ),
            context={
                "instance_count": finding.instance_count,
                "sum_risk_per_trade_pct": finding.sum_risk_per_trade_pct,
                "account_budget_pct": finding.account_budget_pct,
                "instances": finding.instances,
            },
        )
