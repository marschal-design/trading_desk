"""instance_spawner tests — folder layout + DB row + config merge."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.base import PlatformBase, create_engine_for_db
from db.models import Account, Instance, InstanceOverride, Strategy
from modules.strategy_harness import (
    InstanceSpawnError,
    TemplateLoader,
    allocate_instance_magic,
    compute_instance_id,
    despawn_instance,
    spawn_instance,
)
from modules.strategy_harness.instance_spawner import MAGIC_BAND_SIZE

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"


@pytest.fixture
def platform_engine(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "platform.db")
    PlatformBase.metadata.create_all(engine)
    # Seed required FK targets (strategy + account)
    with Session(engine) as session:
        session.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.1.0",
                interface_version=1,
                status="ready",
                enabled=True,
            )
        )
        session.add(
            Account(
                account_id="demo1",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def loaded_dummy():
    return TemplateLoader().load(FIXTURE_ROOT)


class TestComputeInstanceId:
    def test_format(self) -> None:
        assert compute_instance_id("audusd-asia", 1000, "demo1", "run1") == (
            "audusd-asia.1000.demo1.run1"
        )

    def test_with_run_tag_instrument(self) -> None:
        # multi-instrument deployment uses instrument as run_tag
        assert compute_instance_id("multitf-fvg", 1010, "demo3", "xau") == (
            "multitf-fvg.1010.demo3.xau"
        )


class TestSpawnInstance:
    def test_spawn_creates_folder_layout(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        result = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        assert result.instance_id == "dummy.9999.demo1.run1"
        assert result.instance_path.is_dir()
        assert (result.instance_path / "strategy.py").is_file()
        assert (result.instance_path / "config.json").is_file()
        assert (result.instance_path / "logs").is_dir()

    def test_spawn_copies_runtime_support_but_not_dev_files(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        """A template's runtime support (here: vendor/ + a data file) must land in the
        instance folder — a strategy that resolves it via `_HERE` fails at init()
        otherwise — while dev-only entries stay behind.
        """
        template = tmp_path / "template"
        shutil.copytree(FIXTURE_ROOT, template)
        (template / "vendor").mkdir()
        (template / "vendor" / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
        (template / "data.json").write_text("{}\n", encoding="utf-8")
        (template / "docs").mkdir()
        (template / "docs" / "notes.py").write_text("", encoding="utf-8")
        (template / "tests").mkdir()
        (template / "tests" / "test_x.py").write_text("", encoding="utf-8")
        (template / "README.md").write_text("# notes\n", encoding="utf-8")

        result = spawn_instance(
            loaded_template=TemplateLoader().load(template),
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        assert (result.instance_path / "vendor" / "helper.py").is_file()
        assert (result.instance_path / "data.json").is_file()
        assert not (result.instance_path / "docs").exists()
        assert not (result.instance_path / "tests").exists()
        assert not (result.instance_path / "README.md").exists()
        assert not (result.instance_path / "module.json").exists()
        assert not (result.instance_path / "default_config.json").exists()

    def test_spawn_writes_effective_config_with_defaults(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        result = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        cfg = json.loads((result.instance_path / "config.json").read_text())
        # Defaults preserved
        assert cfg["bucket_a_locked"]["signal_every_n_candles"] == 5
        assert cfg["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.5
        # Meta block injected
        assert cfg["_meta"]["instance_id"] == "dummy.9999.demo1.run1"
        assert cfg["_meta"]["template_version"] == "0.2.0"

    def test_spawn_applies_bucket_b_overrides(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        instance_id = "dummy.9999.demo1.run1"
        # Insert override BEFORE spawn
        with Session(platform_engine) as session:
            session.add(
                InstanceOverride(
                    instance_id=instance_id,
                    param_key="risk_per_trade_pct",
                    param_value={"v": 0.25},
                )
            )
            session.commit()

        result = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        cfg = json.loads((result.instance_path / "config.json").read_text())
        assert cfg["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.25
        # Other defaults preserved
        assert cfg["bucket_b_overrideable"]["max_trades_per_day"] == 10

    def test_spawn_rejects_bucket_a_override(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        instance_id = "dummy.9999.demo1.run1"
        with Session(platform_engine) as session:
            session.add(
                InstanceOverride(
                    instance_id=instance_id,
                    param_key="signal_every_n_candles",  # locked!
                    param_value={"v": 1},
                )
            )
            session.commit()

        with pytest.raises(InstanceSpawnError, match="bucket-A locked key"):
            spawn_instance(
                loaded_template=loaded_dummy,
                instance_root=tmp_path / "instances",
                account_id="demo1",
                run_tag="run1",
                engine=platform_engine,
            )

    def test_spawn_writes_db_instance_row(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        with Session(platform_engine) as session:
            row = session.get(Instance, "dummy.9999.demo1.run1")
            assert row is not None
            assert row.strategy_id == "dummy"
            assert row.account_id == "demo1"
            assert row.run_tag == "run1"
            assert row.status == "stopped"

    def test_spawn_refuses_existing_folder(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        with pytest.raises(InstanceSpawnError, match="already exists"):
            spawn_instance(
                loaded_template=loaded_dummy,
                instance_root=tmp_path / "instances",
                account_id="demo1",
                run_tag="run1",
                engine=platform_engine,
            )

    def test_allow_existing_reload_preserves_state_and_magic(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        # FIX#7: the 10.G in-place reload must keep folder/state.json/magic and ONLY
        # regenerate config.json from the edited override (no orphaned positions).
        root = tmp_path / "instances"
        first = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        # Simulate live strategy state + an edited risk% override landing in the DB.
        state = first.instance_path / "state.json"
        state.write_text('{"candles_seen": 42}', encoding="utf-8")
        with Session(platform_engine) as session:
            session.add(
                InstanceOverride(
                    instance_id=first.instance_id,
                    param_key="risk_per_trade_pct",
                    param_value={"v": 0.1},
                )
            )
            session.commit()

        second = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
            allow_existing=True,
        )
        # Magic reused (open broker positions stay attributable)
        assert second.magic == first.magic
        # state.json untouched (strategy state survives a risk edit)
        assert json.loads(state.read_text())["candles_seen"] == 42
        # config.json regenerated with the new override
        cfg = json.loads((second.instance_path / "config.json").read_text())
        assert cfg["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.1

    def test_multi_instance_isolation(self, tmp_path: Path, platform_engine, loaded_dummy) -> None:
        # Two instances of same template, different run_tags
        r1 = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        r2 = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run2",
            engine=platform_engine,
        )
        assert r1.instance_id != r2.instance_id
        assert r1.instance_path != r2.instance_path

        # Both DB rows present
        with Session(platform_engine) as session:
            rows = session.execute(select(Instance)).scalars().all()
            assert len(rows) == 2

        # Bucket-B override on run1 should not bleed into run2
        with Session(platform_engine) as session:
            session.add(
                InstanceOverride(
                    instance_id=r1.instance_id,
                    param_key="risk_per_trade_pct",
                    param_value={"v": 0.1},
                )
            )
            session.commit()

        cfg1 = json.loads((r1.instance_path / "config.json").read_text())
        cfg2 = json.loads((r2.instance_path / "config.json").read_text())
        # cfg1 was written BEFORE override → still has default
        assert cfg1["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.5
        # cfg2 written from same default → also default
        assert cfg2["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.5


class TestTemplateExtras:
    """A template's own top-level config block (e.g. a mode selector)."""

    def test_extras_are_hoisted_into_the_instance_config(
        self, tmp_path: Path, platform_engine
    ) -> None:
        template = tmp_path / "template"
        shutil.copytree(FIXTURE_ROOT, template)
        config = json.loads((template / "default_config.json").read_text(encoding="utf-8"))
        config["template_extras"] = {
            "_comment": "documentation, not config",
            "regime_filter": {"mode": "trend_20w_4w"},
        }
        (template / "default_config.json").write_text(json.dumps(config), encoding="utf-8")
        loaded = TemplateLoader().load(template)

        result = spawn_instance(
            loaded_template=loaded,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )

        written = json.loads((result.instance_path / "config.json").read_text(encoding="utf-8"))
        assert written["regime_filter"] == {"mode": "trend_20w_4w"}
        assert "_comment" not in written
        assert result.effective_config["regime_filter"] == {"mode": "trend_20w_4w"}

    def test_extras_may_not_shadow_a_platform_key(self, tmp_path: Path, platform_engine) -> None:
        template = tmp_path / "template"
        shutil.copytree(FIXTURE_ROOT, template)
        config = json.loads((template / "default_config.json").read_text(encoding="utf-8"))
        config["template_extras"] = {"bucket_b_overrideable": {"risk_per_trade_pct": 99.0}}
        (template / "default_config.json").write_text(json.dumps(config), encoding="utf-8")
        loaded = TemplateLoader().load(template)

        with pytest.raises(InstanceSpawnError, match="reserved keys"):
            spawn_instance(
                loaded_template=loaded,
                instance_root=tmp_path / "instances",
                account_id="demo1",
                run_tag="run1",
                engine=platform_engine,
            )


class TestInstanceMagic:
    """Phase 9 (D2): per-instance magic — unique, persistent, banded."""

    def test_spawn_assigns_instance_magic_in_band(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        r = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        base = 9999  # dummy magic_base
        assert base * MAGIC_BAND_SIZE < r.magic <= base * MAGIC_BAND_SIZE + (MAGIC_BAND_SIZE - 1)
        # base itself is never used as a live tag
        assert r.magic != base
        # persisted on the Instance row
        with Session(platform_engine) as s:
            assert s.get(Instance, r.instance_id).magic == r.magic

    def test_instance_id_uses_magic_base_not_instance_magic(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        r = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        # id-slot holds the stable base (9999), NOT the unique instance magic
        assert r.instance_id == "dummy.9999.demo1.run1"
        assert str(r.magic) not in r.instance_id

    def test_two_configs_get_distinct_magics(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        # V10a / V10b style: same template + account, different run_tags
        a = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="v10a",
            engine=platform_engine,
        )
        b = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=tmp_path / "instances",
            account_id="demo1",
            run_tag="v10b",
            engine=platform_engine,
        )
        assert a.magic != b.magic  # the whole point — no broker collision

    def test_rehydration_keeps_magic_when_row_survives(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        """Crash-recovery: the Instance row (with its magic) survives but the
        folder was lost. Respawn must REUSE the persisted magic so an open MT5
        position stays attributable to this instance.
        """
        import shutil

        instance_root = tmp_path / "instances"
        first = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=instance_root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        magic1 = first.magic
        # Wipe ONLY the folder (row stays) — simulates partial crash state
        shutil.rmtree(first.instance_path)
        second = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=instance_root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        assert second.magic == magic1  # reused from the surviving row

    def test_full_despawn_then_respawn_allocates_from_band(
        self, tmp_path: Path, platform_engine, loaded_dummy
    ) -> None:
        """Full teardown (row + folder gone) = a NEW deployment; respawn
        allocates the lowest free magic in the band (here: same slot, band empty).
        """
        instance_root = tmp_path / "instances"
        first = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=instance_root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        magic1 = first.magic
        despawn_instance(
            instance_id=first.instance_id, instance_root=instance_root, engine=platform_engine
        )
        second = spawn_instance(
            loaded_template=loaded_dummy,
            instance_root=instance_root,
            account_id="demo1",
            run_tag="run1",
            engine=platform_engine,
        )
        assert second.magic == magic1  # lowest free slot, band was emptied

    def test_allocate_is_monotonic_and_collision_free(self, platform_engine, loaded_dummy) -> None:
        # allocate_instance_magic without spawning: first call gives band start+0
        m1 = allocate_instance_magic(platform_engine, 9999)
        assert m1 == 9999 * MAGIC_BAND_SIZE + 1
        # still m1 until something is persisted (pure allocator, no side effect)
        assert allocate_instance_magic(platform_engine, 9999) == m1
