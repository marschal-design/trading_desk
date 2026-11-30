"""Template loader tests — schema validation + class inspection + DB register."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from db.base import create_engine_for_db
from db.models import Strategy
from modules.strategy_harness import (
    LoadedTemplate,
    StrategyBase,
    TemplateLoader,
    TemplateLoaderError,
)

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"


@pytest.fixture
def dummy_template_copy(tmp_path: Path) -> Path:
    """Make a working copy of the dummy strategy fixture for mutation tests."""
    dest = tmp_path / "dummy"
    shutil.copytree(FIXTURE_ROOT, dest)
    # Remove the __init__.py + tests subfolder so loader sees only template files
    init_py = dest / "__init__.py"
    if init_py.exists():
        init_py.unlink()
    tests_dir = dest / "tests"
    if tests_dir.exists():
        shutil.rmtree(tests_dir)
    return dest


@pytest.fixture
def platform_engine(tmp_path: Path):
    """Init a real platform.db for register() tests."""
    from db.base import PlatformBase

    engine = create_engine_for_db(tmp_path / "platform.db")
    PlatformBase.metadata.create_all(engine)
    yield engine
    engine.dispose()


# ---------- Valid load ----------


class TestValidLoad:
    def test_loads_dummy_fixture(self) -> None:
        loader = TemplateLoader()
        result = loader.load(FIXTURE_ROOT)
        assert isinstance(result, LoadedTemplate)
        assert result.module_json.name == "dummy"
        assert result.module_json.magic_base == 9999
        assert result.default_config.schema_version == 1
        assert issubclass(result.strategy_class, StrategyBase)
        assert result.strategy_class.name == "dummy"

    def test_loaded_class_is_instantiable(self, tmp_path: Path) -> None:
        loader = TemplateLoader()
        result = loader.load(FIXTURE_ROOT)
        instance = result.strategy_class(instance_path=tmp_path)
        assert instance.init() is True


# ---------- Bad path ----------


class TestBadPath:
    def test_path_does_not_exist(self, tmp_path: Path) -> None:
        loader = TemplateLoader()
        with pytest.raises(TemplateLoaderError, match="not a directory"):
            loader.load(tmp_path / "does_not_exist")

    def test_path_is_file_not_dir(self, tmp_path: Path) -> None:
        f = tmp_path / "imafile.txt"
        f.write_text("nope")
        loader = TemplateLoader()
        with pytest.raises(TemplateLoaderError, match="not a directory"):
            loader.load(f)


# ---------- Missing files ----------


class TestMissingFiles:
    def test_missing_module_json(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "module.json").unlink()
        with pytest.raises(TemplateLoaderError, match="module.json missing"):
            TemplateLoader().load(dummy_template_copy)

    def test_missing_default_config(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "default_config.json").unlink()
        with pytest.raises(TemplateLoaderError, match="default_config.json missing"):
            TemplateLoader().load(dummy_template_copy)

    def test_missing_strategy_py(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "strategy.py").unlink()
        with pytest.raises(TemplateLoaderError, match="strategy.py missing"):
            TemplateLoader().load(dummy_template_copy)


# ---------- Schema invalid ----------


class TestSchemaInvalid:
    def test_module_json_not_valid_json(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "module.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="not valid JSON"):
            TemplateLoader().load(dummy_template_copy)

    def test_module_json_missing_required_field(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        del data["instruments"]
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="schema invalid"):
            TemplateLoader().load(dummy_template_copy)

    def test_module_json_invalid_deployment_mode(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["deployment_mode"] = "yolo"
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="schema invalid"):
            TemplateLoader().load(dummy_template_copy)

    def test_module_json_negative_magic(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["magic_base"] = -5
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="schema invalid"):
            TemplateLoader().load(dummy_template_copy)

    def test_module_json_extra_field_rejected(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["unauthorized_field"] = "bypass_check"
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="schema invalid"):
            TemplateLoader().load(dummy_template_copy)

    def test_default_config_missing_schema_version(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "default_config.json"
        data = json.loads(p.read_text())
        del data["schema_version"]
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="schema invalid"):
            TemplateLoader().load(dummy_template_copy)


# ---------- Strategy class issues ----------


class TestStrategyClassValidation:
    def test_strategy_py_with_no_strategy_class(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "strategy.py").write_text("x = 42\n", encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="no StrategyBase subclass"):
            TemplateLoader().load(dummy_template_copy)

    def test_strategy_py_with_multiple_classes(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "strategy.py").write_text(
            """
from modules.strategy_harness import StrategyBase

class A(StrategyBase):
    name = "dummy"
    magic_base = 9999
    template_version = "0.1.0"
    def init(self): return True
    def start(self, h): return True
    def stop(self): return True
    def kill(self): return True
    def heartbeat(self): return {}
    def get_state(self): return {}
    def update_config(self, d): return True

class B(StrategyBase):
    name = "dummy"
    magic_base = 9999
    template_version = "0.1.0"
    def init(self): return True
    def start(self, h): return True
    def stop(self): return True
    def kill(self): return True
    def heartbeat(self): return {}
    def get_state(self): return {}
    def update_config(self, d): return True
""",
            encoding="utf-8",
        )
        with pytest.raises(TemplateLoaderError, match="multiple StrategyBase subclasses"):
            TemplateLoader().load(dummy_template_copy)

    def test_strategy_py_import_error(self, dummy_template_copy: Path) -> None:
        (dummy_template_copy / "strategy.py").write_text(
            "import this_module_does_not_exist_xyz\n", encoding="utf-8"
        )
        with pytest.raises(TemplateLoaderError, match="failed to import"):
            TemplateLoader().load(dummy_template_copy)

    def test_class_magic_mismatch_with_module_json(self, dummy_template_copy: Path) -> None:
        # Change module.json magic_base but leave class at 9999
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["magic_base"] = 1234
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="magic_base mismatch"):
            TemplateLoader().load(dummy_template_copy)

    def test_class_template_version_mismatch(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["template_version"] = "9.9.9"
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="template_version mismatch"):
            TemplateLoader().load(dummy_template_copy)


# ---------- Interface version ----------


class TestInterfaceVersion:
    def test_unsupported_interface_version_rejected(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["interface_version"] = 99
        p.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(TemplateLoaderError, match="interface_version 99 not supported"):
            TemplateLoader().load(dummy_template_copy)

    def test_custom_supported_versions(self, dummy_template_copy: Path) -> None:
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["interface_version"] = 2
        p.write_text(json.dumps(data), encoding="utf-8")
        loader = TemplateLoader(supported_interface_versions=(1, 2))
        # Should now load fine
        result = loader.load(dummy_template_copy)
        assert result.module_json.interface_version == 2


# ---------- DB registration ----------


class TestRegister:
    def test_register_inserts_new_row(self, platform_engine, dummy_template_copy: Path) -> None:
        loaded = TemplateLoader().load(dummy_template_copy)
        row = TemplateLoader.register(loaded, platform_engine)
        assert row.strategy_id == "dummy"
        assert row.magic_base == 9999
        assert row.status == "draft"
        assert row.enabled is False
        assert row.template_version == "0.2.0"

    def test_register_idempotent_on_same_name(
        self, platform_engine, dummy_template_copy: Path
    ) -> None:
        loaded = TemplateLoader().load(dummy_template_copy)
        TemplateLoader.register(loaded, platform_engine)

        # Bump template_version, reload, register again
        p = dummy_template_copy / "module.json"
        data = json.loads(p.read_text())
        data["template_version"] = "0.2.0"
        p.write_text(json.dumps(data), encoding="utf-8")
        # Patch class attribute too so loader passes
        sp = dummy_template_copy / "strategy.py"
        sp.write_text(
            sp.read_text(encoding="utf-8").replace(
                'template_version = "0.1.0"', 'template_version = "0.2.0"'
            ),
            encoding="utf-8",
        )
        loaded2 = TemplateLoader().load(dummy_template_copy)
        row2 = TemplateLoader.register(loaded2, platform_engine, status="ready")
        assert row2.template_version == "0.2.0"
        assert row2.status == "ready"

        from sqlalchemy import select
        from sqlalchemy.orm import Session

        with Session(platform_engine) as session:
            count = session.scalar(select(Strategy).where(Strategy.strategy_id == "dummy"))
            # Just verify there's one
            all_rows = session.execute(select(Strategy)).scalars().all()
            assert len(all_rows) == 1
            assert count is not None

    def test_register_magic_collision_with_different_strategy(
        self, platform_engine, dummy_template_copy: Path, tmp_path: Path
    ) -> None:
        # Register dummy as magic=9999
        loaded = TemplateLoader().load(dummy_template_copy)
        TemplateLoader.register(loaded, platform_engine)

        # Make a 2nd template with different name but same magic
        other = tmp_path / "other_template"
        shutil.copytree(dummy_template_copy, other)
        for fname in ("module.json",):
            p = other / fname
            data = json.loads(p.read_text())
            data["name"] = "other"
            p.write_text(json.dumps(data), encoding="utf-8")
        sp = other / "strategy.py"
        sp.write_text(
            sp.read_text(encoding="utf-8").replace('name = "dummy"', 'name = "other"'),
            encoding="utf-8",
        )

        loaded2 = TemplateLoader().load(other)
        with pytest.raises(IntegrityError):
            TemplateLoader.register(loaded2, platform_engine)


# ---------- shared_library_deps validation (Phase 7+) ----------


class TestSharedLibraryDepsValidation:
    """Validate that TemplateLoader checks module.json.shared_library_deps
    against installed `strategies._shared` versions. Phase 7+ feature.
    """

    def test_dummy_template_no_deps_loads_fine(self) -> None:
        """Backwards compat: dummy_strategy declares no shared deps. Must still load."""
        loader = TemplateLoader()
        result = loader.load(FIXTURE_ROOT)
        assert result.module_json.shared_library_deps == []

    def test_template_with_valid_dep_loads(self, dummy_template_copy: Path) -> None:
        """Template declares a real helper with met min_version → loads."""
        mj_path = dummy_template_copy / "module.json"
        data = json.loads(mj_path.read_text(encoding="utf-8"))
        data["shared_library_deps"] = [{"module": "bar_utils", "min_version": "1.0.0"}]
        mj_path.write_text(json.dumps(data), encoding="utf-8")

        result = TemplateLoader().load(dummy_template_copy)
        assert len(result.module_json.shared_library_deps) == 1
        assert result.module_json.shared_library_deps[0].module == "bar_utils"

    def test_template_with_unknown_helper_rejected(self, dummy_template_copy: Path) -> None:
        """Template declares a helper that doesn't exist in registry → reject."""
        mj_path = dummy_template_copy / "module.json"
        data = json.loads(mj_path.read_text(encoding="utf-8"))
        data["shared_library_deps"] = [{"module": "nonexistent_helper", "min_version": "1.0.0"}]
        mj_path.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(TemplateLoaderError) as exc_info:
            TemplateLoader().load(dummy_template_copy)
        assert "nonexistent_helper" in str(exc_info.value)
        assert "shared_library_deps validation failed" in str(exc_info.value)

    def test_template_with_too_old_version_rejected(self, dummy_template_copy: Path) -> None:
        """Template declares min_version that exceeds installed → reject."""
        mj_path = dummy_template_copy / "module.json"
        data = json.loads(mj_path.read_text(encoding="utf-8"))
        data["shared_library_deps"] = [{"module": "bar_utils", "min_version": "999.0.0"}]
        mj_path.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(TemplateLoaderError) as exc_info:
            TemplateLoader().load(dummy_template_copy)
        assert "bar_utils" in str(exc_info.value)
        assert "999.0.0" in str(exc_info.value)
