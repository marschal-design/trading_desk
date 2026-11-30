"""`strategy.rescan_templates` — importing a strategy folder without a restart."""

from __future__ import annotations

import contextlib
import json
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.base import AnalyticsBase, JournalsBase, PlatformBase, create_engine_for_db
from db.models import Strategy
from modules.paper_trader import load_default_costs
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig

_TEST_PORT = 28821
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
FIXTURE = REPO_ROOT / "desk" / "code" / "tests" / "fixtures" / "dummy_strategy"
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


@contextlib.asynccontextmanager
async def _bus() -> AsyncIterator[str]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield _TEST_URL
    finally:
        await server.stop()


def _copy_template(dest: Path) -> None:
    """Copy the fixture without `__pycache__` (stale bytecode would mask edits)."""
    dest.mkdir(parents=True)
    for path in FIXTURE.iterdir():
        if path.is_file():
            shutil.copy2(path, dest / path.name)


def _rename_template(folder: Path, *, name: str, magic_base: int) -> None:
    module_json = folder / "module.json"
    data = json.loads(module_json.read_text(encoding="utf-8"))
    data["name"] = name
    data["magic_base"] = magic_base
    module_json.write_text(json.dumps(data), encoding="utf-8")
    strategy_py = folder / "strategy.py"
    strategy_py.write_text(
        strategy_py.read_text(encoding="utf-8")
        .replace('name = "dummy"', f'name = "{name}"')
        .replace("magic_base = 9999", f"magic_base = {magic_base}"),
        encoding="utf-8",
    )


@pytest.fixture
def engines(tmp_path: Path):
    p = create_engine_for_db(tmp_path / "platform.db")
    j = create_engine_for_db(tmp_path / "journals.db")
    a = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(p)
    JournalsBase.metadata.create_all(j)
    AnalyticsBase.metadata.create_all(a)
    yield p, j
    for e in (p, j, a):
        e.dispose()


@pytest.mark.asyncio
async def test_rescan_picks_up_a_new_folder_and_registers_it(engines, tmp_path: Path) -> None:
    p, j = engines
    root = tmp_path / "strategies"
    _copy_template(root / "dummy")

    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": root / "dummy"},
            templates_root=root,
            instance_root=tmp_path / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        )
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0, spawn_config=cfg)
        await wg.start()
        try:
            first = await client.call("strategy.rescan_templates", {}, timeout_s=10.0)
            assert first.ok is True
            assert first.result["loaded"] == ["dummy"]
            assert first.result["added"] == []

            _copy_template(root / "dummy_two")
            _rename_template(root / "dummy_two", name="dummy_two", magic_base=9998)

            second = await client.call("strategy.rescan_templates", {}, timeout_s=10.0)
            assert second.ok is True
            assert second.result["root"] == str(root)
            # The cockpit shows `root_display`; here the root lives outside the checkout,
            # so there is nothing to relativise and the absolute path is the honest answer.
            assert second.result["root_display"] == str(root)
            assert second.result["added"] == ["dummy_two"]
            assert second.result["problems"] == []
            assert sorted(second.result["loaded"]) == ["dummy", "dummy_two"]

            # The spawn catalogue is the same dict object, swapped in place.
            assert sorted(cfg.template_dirs) == ["dummy", "dummy_two"]
            assert cfg.template_dirs["dummy_two"] == root / "dummy_two"

            with Session(p) as s:
                row = s.get(Strategy, "dummy_two")
                assert row is not None
                assert row.status == "ready"
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_rescan_reports_bad_folders_and_keeps_the_good_ones(engines, tmp_path: Path) -> None:
    p, j = engines
    root = tmp_path / "strategies"
    _copy_template(root / "dummy")
    broken = root / "broken"
    broken.mkdir()
    (broken / "module.json").write_text('{"name": "broken"}', encoding="utf-8")

    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={},
            templates_root=root,
            instance_root=tmp_path / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        )
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0, spawn_config=cfg)
        await wg.start()
        try:
            result = await client.call("strategy.rescan_templates", {}, timeout_s=10.0)
            assert result.ok is True
            assert result.result["loaded"] == ["dummy"]
            problems = result.result["problems"]
            assert [problem["folder"] for problem in problems] == ["broken"]
            assert problems[0]["reason"]
            assert sorted(cfg.template_dirs) == ["dummy"]
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_rescan_does_not_undo_an_enabled_strategy(engines, tmp_path: Path) -> None:
    p, j = engines
    root = tmp_path / "strategies"
    _copy_template(root / "dummy")
    with Session(p) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(root / "dummy"),
                template_version="0.2.0",
                interface_version=2,
                status="ready",
                enabled=True,
            )
        )
        s.commit()

    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": root / "dummy"},
            templates_root=root,
            instance_root=tmp_path / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        )
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0, spawn_config=cfg)
        await wg.start()
        try:
            result = await client.call("strategy.rescan_templates", {}, timeout_s=10.0)
            assert result.ok is True
            with Session(p) as s:
                row = s.get(Strategy, "dummy")
                assert row is not None
                assert row.enabled is True
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_rescan_without_spawn_config_is_denied() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call("strategy.rescan_templates", {}, timeout_s=5.0)
            assert result.ok is False
            assert result.code == "no_subscriber"
        finally:
            await wg.stop()
            await client.close()
