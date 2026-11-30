"""FindingsStore tests — write/read/filter/transitions."""

from __future__ import annotations

from pathlib import Path

import pytest

from db.base import AnalyticsBase, create_engine_for_db
from modules.analytics import FindingSeverity, FindingsStore, FindingStatus


@pytest.fixture
def store(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "analytics.db")
    AnalyticsBase.metadata.create_all(engine)
    yield FindingsStore(engine)
    engine.dispose()


class TestWrite:
    def test_write_finding_returns_id(self, store) -> None:
        fid = store.write_finding(
            source_module="strategy-grouping",
            severity=FindingSeverity.WARN,
            category="same_instrument_concentration",
            subject_type="account",
            subject_id="demo1",
            message="3 XAU strategies on demo1",
        )
        assert fid > 0

    def test_write_accepts_string_severity(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity="info",
            category="x",
            subject_type="account",
            subject_id="a",
            message="m",
        )
        f = store.get(fid)
        assert f is not None
        assert f.severity == FindingSeverity.INFO

    def test_context_persists(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="instance",
            subject_id="dummy.9999.demo1.run1",
            message="m",
            context={"instruments": ["XAUUSD", "XAGUSD"], "count": 3},
        )
        f = store.get(fid)
        assert f is not None
        assert f.context["instruments"] == ["XAUUSD", "XAGUSD"]
        assert f.context["count"] == 3


class TestList:
    def test_list_open_newest_first(self, store) -> None:
        ids = []
        for i in range(3):
            ids.append(
                store.write_finding(
                    source_module="t",
                    severity=FindingSeverity.WARN,
                    category=f"cat{i}",
                    subject_type="account",
                    subject_id="demo1",
                    message=f"msg{i}",
                )
            )
        out = store.list_open()
        # Newest first → reverse insertion order
        assert [f.id for f in out] == list(reversed(ids))

    def test_list_open_filters_by_source(self, store) -> None:
        store.write_finding(
            source_module="grouping",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m1",
        )
        store.write_finding(
            source_module="claude",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m2",
        )
        only_grouping = store.list_open(source_module="grouping")
        assert len(only_grouping) == 1
        assert only_grouping[0].message == "m1"

    def test_list_open_filters_by_severity(self, store) -> None:
        store.write_finding(
            source_module="t",
            severity=FindingSeverity.INFO,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m1",
        )
        store.write_finding(
            source_module="t",
            severity=FindingSeverity.CRITICAL,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m2",
        )
        crits = store.list_open(severity=FindingSeverity.CRITICAL)
        assert len(crits) == 1
        assert crits[0].message == "m2"

    def test_count_open_by_category(self, store) -> None:
        for cat in ["a", "a", "b", "c", "c", "c"]:
            store.write_finding(
                source_module="t",
                severity=FindingSeverity.WARN,
                category=cat,
                subject_type="account",
                subject_id="x",
                message="m",
            )
        counts = store.count_open_by_category()
        assert counts == {"a": 2, "b": 1, "c": 3}


class TestTransitions:
    def test_acknowledge_changes_status(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m",
        )
        assert store.acknowledge(fid, by="operator", note="seen") is True
        f = store.get(fid)
        assert f is not None
        assert f.status == FindingStatus.ACKNOWLEDGED

    def test_resolve_changes_status(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m",
        )
        assert store.resolve(fid, by="operator") is True
        f = store.get(fid)
        assert f is not None
        assert f.status == FindingStatus.RESOLVED

    def test_dismiss_changes_status(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m",
        )
        assert store.dismiss(fid, by="operator", note="false positive") is True

    def test_transition_returns_false_for_unknown(self, store) -> None:
        assert store.acknowledge(99999, by="x") is False

    def test_acknowledged_finding_not_in_list_open(self, store) -> None:
        fid = store.write_finding(
            source_module="t",
            severity=FindingSeverity.WARN,
            category="x",
            subject_type="account",
            subject_id="a",
            message="m",
        )
        store.acknowledge(fid, by="operator")
        assert store.list_open() == []
