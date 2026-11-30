"""Tests for despawn_instance + the manifest reconciler (Phase 8f.3).

Covers gaps C (despawn), E (boot rehydration = reconcile), #1 (programmatic
spawn), #4 (overrides written by reconciler). Pure DB+disk path — no bus.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.base import PlatformBase, create_engine_for_db
from db.models import Account, Instance, InstanceOverride, Strategy
from modules.deployment import (
    DeploymentManifest,
    ReconcileResult,
    reconcile,
)
from modules.deployment.manifest import ManifestAccount, ManifestInstance
from modules.strategy_harness import (
    TemplateLoader,
    compute_instance_id,
    despawn_instance,
    spawn_instance,
    write_overrides,
)

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"
# dummy module.json: name="dummy", magic=9999
DUMMY_MAGIC = 9999


@pytest.fixture
def platform_engine(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "platform.db")
    PlatformBase.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=DUMMY_MAGIC,
                template_path=str(FIXTURE_ROOT),
                template_version="0.1.0",
                interface_version=2,
                status="ready",
                enabled=True,
            )
        )
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def loaded_dummy():
    return TemplateLoader().load(FIXTURE_ROOT)


def _manifest(instances: list[ManifestInstance], accounts: list[ManifestAccount] | None = None):
    if accounts is None:
        accounts = [
            ManifestAccount(account_id="ic_demo_5", broker="ic_markets", account_type="paper"),
            ManifestAccount(account_id="ic_demo_6", broker="ic_markets", account_type="paper"),
        ]
    return DeploymentManifest(
        schema_version=1,
        templates={"dummy": str(FIXTURE_ROOT)},
        accounts=accounts,
        instances=instances,
    )


def _reconcile(manifest, platform_engine, tmp_path, **kw) -> ReconcileResult:
    return reconcile(
        manifest,
        platform_engine=platform_engine,
        instance_root=tmp_path / "instances",
        repo_root=tmp_path,  # templates are absolute in test manifest, so root unused
        **kw,
    )


# ---------- despawn_instance ----------


class TestDespawn:
    def test_despawn_removes_folder_row_and_overrides(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        with Session(platform_engine) as s:
            s.add(Account(account_id="demo1", broker="ic_markets", account_type="paper"))
            s.commit()
        instance_root = tmp_path / "instances"
        iid = compute_instance_id("dummy", DUMMY_MAGIC, "demo1", "run1")
        write_overrides(platform_engine, iid, {"risk_per_trade_pct": 0.25})
        spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=instance_root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        assert (instance_root / iid).exists()

        removed = despawn_instance(
            instance_id=iid, instance_root=instance_root, engine=platform_engine
        )
        assert removed is True
        assert not (instance_root / iid).exists()
        with Session(platform_engine) as s:
            assert s.get(Instance, iid) is None
            ovs = (
                s.execute(select(InstanceOverride).where(InstanceOverride.instance_id == iid))
                .scalars()
                .all()
            )
            assert ovs == []

    def test_despawn_idempotent(self, tmp_path: Path, platform_engine) -> None:
        iid = compute_instance_id("dummy", DUMMY_MAGIC, "demo1", "ghost")
        # nothing ever spawned
        assert (
            despawn_instance(
                instance_id=iid, instance_root=tmp_path / "instances", engine=platform_engine
            )
            is False
        )

    def test_despawn_then_respawn_succeeds(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        with Session(platform_engine) as s:
            s.add(Account(account_id="demo1", broker="ic_markets", account_type="paper"))
            s.commit()
        instance_root = tmp_path / "instances"
        for _ in range(2):
            spawn_instance(
                loaded_template=loaded_dummy,
                instance_root=instance_root,
                account_id="demo1",
                run_tag="run1",
                engine=platform_engine,
            )
            iid = compute_instance_id("dummy", DUMMY_MAGIC, "demo1", "run1")
            despawn_instance(instance_id=iid, instance_root=instance_root, engine=platform_engine)
        # second spawn would have raised InstanceSpawnError without the despawn


# ---------- reconcile ----------


class TestReconcileSpawn:
    def test_spawns_two_instances_from_empty(self, tmp_path: Path, platform_engine) -> None:
        m = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
                ManifestInstance(
                    strategy_id="dummy",
                    account_id="ic_demo_6",
                    run_tag="v11",
                    overrides={"risk_per_trade_pct": 0.25},
                ),
            ]
        )
        res = _reconcile(m, platform_engine, tmp_path)
        assert len(res.spawned) == 2
        assert res.despawned == []
        assert sorted(res.accounts_created) == ["ic_demo_5", "ic_demo_6"]

        iid5 = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_5", "v10")
        iid6 = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_6", "v11")
        with Session(platform_engine) as s:
            assert s.get(Instance, iid5) is not None
            assert s.get(Instance, iid6) is not None
            assert s.get(Account, "ic_demo_5") is not None
        # distinct instance ids + folders
        assert iid5 != iid6
        assert (tmp_path / "instances" / iid5).exists()
        assert (tmp_path / "instances" / iid6).exists()

    def test_overrides_applied_to_config(self, tmp_path: Path, platform_engine) -> None:
        m = _manifest(
            [
                ManifestInstance(
                    strategy_id="dummy",
                    account_id="ic_demo_6",
                    run_tag="v11",
                    overrides={"risk_per_trade_pct": 0.25},
                ),
            ]
        )
        _reconcile(m, platform_engine, tmp_path)
        iid = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_6", "v11")
        # override row persisted (with {"v": ...} wrapper)
        with Session(platform_engine) as s:
            row = s.get(InstanceOverride, (iid, "risk_per_trade_pct"))
            assert row is not None
            assert row.param_value == {"v": 0.25}
        # and merged into the spawned config.json bucket_b
        cfg = json.loads((tmp_path / "instances" / iid / "config.json").read_text())
        assert cfg["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.25

    def test_spawn_hook_called_per_spawn(self, tmp_path: Path, platform_engine) -> None:
        seen: list[str] = []
        m = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        _reconcile(
            m, platform_engine, tmp_path, spawn_hook=lambda sp, lt: seen.append(sp.instance_id)
        )
        assert seen == [compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_5", "v10")]


class TestReconcileIdempotent:
    def test_second_run_is_noop(self, tmp_path: Path, platform_engine) -> None:
        m = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        _reconcile(m, platform_engine, tmp_path)
        res2 = _reconcile(m, platform_engine, tmp_path)
        assert res2.spawned == []
        assert res2.despawned == []
        assert len(res2.unchanged) == 1
        assert res2.accounts_created == []


class TestReconcileDespawn:
    def test_removes_instance_not_in_manifest(self, tmp_path: Path, platform_engine) -> None:
        m_two = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_6", run_tag="v11"),
            ]
        )
        _reconcile(m_two, platform_engine, tmp_path)

        # New manifest drops ic_demo_6
        m_one = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        res = _reconcile(m_one, platform_engine, tmp_path, prune=True)
        iid6 = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_6", "v11")
        assert res.despawned == [iid6]
        with Session(platform_engine) as s:
            assert s.get(Instance, iid6) is None
        assert not (tmp_path / "instances" / iid6).exists()

    def test_despawn_hook_called(self, tmp_path: Path, platform_engine) -> None:
        m_one = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        _reconcile(m_one, platform_engine, tmp_path)
        stopped: list[str] = []
        m_empty = _manifest([])
        _reconcile(m_empty, platform_engine, tmp_path, despawn_hook=stopped.append, prune=True)
        assert stopped == [compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_5", "v10")]


class TestReconcileDryRun:
    def test_dry_run_mutates_nothing(self, tmp_path: Path, platform_engine) -> None:
        m = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        res = _reconcile(m, platform_engine, tmp_path, dry_run=True)
        assert len(res.spawned) == 1
        assert res.dry_run is True
        iid = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_5", "v10")
        with Session(platform_engine) as s:
            assert s.get(Instance, iid) is None
            assert s.get(Account, "ic_demo_5") is None
        assert not (tmp_path / "instances" / iid).exists()


class TestReconcileRehydration:
    def test_reconcile_respawns_after_folder_loss(self, tmp_path: Path, platform_engine) -> None:
        """Simulates a partial-state restart: DB row + folder gone, manifest intact.
        Reconcile re-spawns to match the manifest (the boot rehydration path).
        """
        m = _manifest(
            [
                ManifestInstance(strategy_id="dummy", account_id="ic_demo_5", run_tag="v10"),
            ]
        )
        _reconcile(m, platform_engine, tmp_path)
        iid = compute_instance_id("dummy", DUMMY_MAGIC, "ic_demo_5", "v10")
        # Wipe as if crashed before persistence completed
        despawn_instance(
            instance_id=iid, instance_root=tmp_path / "instances", engine=platform_engine
        )
        # Boot reconcile re-creates it
        res = _reconcile(m, platform_engine, tmp_path)
        assert res.spawned == [iid]
        assert (tmp_path / "instances" / iid).exists()
