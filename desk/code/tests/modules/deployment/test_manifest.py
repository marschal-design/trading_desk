"""Tests for the deployment manifest model + loader + validation (Phase 8f.2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from modules.deployment import (
    DeploymentManifest,
    ManifestError,
    load_manifest,
)


def _write(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _fake_repo(tmp_path: Path, template_ids: list[str]) -> Path:
    """Create a fake repo root with template folders so existence checks pass."""
    for sid in template_ids:
        (tmp_path / "desk" / "strategies" / sid).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _valid_manifest_dict() -> dict:
    return {
        "schema_version": 1,
        "templates": {"v2-btc-simpel": "desk/strategies/v2-btc-simpel"},
        "accounts": [
            {"account_id": "ic_demo_5", "broker": "ic_markets", "account_type": "paper"},
            {"account_id": "ic_demo_6", "broker": "ic_markets", "account_type": "paper"},
        ],
        "instances": [
            {
                "strategy_id": "v2-btc-simpel",
                "account_id": "ic_demo_5",
                "run_tag": "v10",
                "overrides": {},
            },
            {
                "strategy_id": "v2-btc-simpel",
                "account_id": "ic_demo_6",
                "run_tag": "v11",
                "overrides": {"entry_fib": 0.60},
            },
        ],
    }


class TestLoadValid:
    def test_loads_valid_manifest(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        p = _write(tmp_path / "manifest.json", _valid_manifest_dict())
        m = load_manifest(p, repo_root=root)
        assert isinstance(m, DeploymentManifest)
        assert m.schema_version == 1
        assert m.account_ids() == {"ic_demo_5", "ic_demo_6"}
        assert len(m.instances) == 2

    def test_template_dirs_resolves_relative_to_repo_root(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        p = _write(tmp_path / "manifest.json", _valid_manifest_dict())
        m = load_manifest(p, repo_root=root)
        dirs = m.template_dirs(root)
        assert dirs["v2-btc-simpel"] == root / "desk" / "strategies" / "v2-btc-simpel"
        assert dirs["v2-btc-simpel"].is_absolute()

    def test_overrides_preserved(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        p = _write(tmp_path / "manifest.json", _valid_manifest_dict())
        m = load_manifest(p, repo_root=root)
        v11 = next(i for i in m.instances if i.run_tag == "v11")
        assert v11.overrides == {"entry_fib": 0.60}
        v10 = next(i for i in m.instances if i.run_tag == "v10")
        assert v10.overrides == {}

    def test_account_by_id(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        p = _write(tmp_path / "manifest.json", _valid_manifest_dict())
        m = load_manifest(p, repo_root=root)
        assert m.account_by_id("ic_demo_5").account_type == "paper"
        assert m.account_by_id("nope") is None

    def test_initial_balance_usd_parses_and_defaults(self, tmp_path: Path) -> None:
        # 10.E-2: optional per-account funded-balance anchor; default None.
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        data = _valid_manifest_dict()
        data["accounts"][0]["initial_balance_usd"] = 100000
        p = _write(tmp_path / "manifest.json", data)
        m = load_manifest(p, repo_root=root)
        assert m.account_by_id("ic_demo_5").initial_balance_usd == 100000.0
        assert m.account_by_id("ic_demo_6").initial_balance_usd is None  # default


class TestLoadErrors:
    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(ManifestError, match="not found"):
            load_manifest(tmp_path / "nope.json", repo_root=tmp_path)

    def test_bad_json(self, tmp_path: Path) -> None:
        p = tmp_path / "manifest.json"
        p.write_text("{not json", encoding="utf-8")
        with pytest.raises(ManifestError, match="not valid JSON"):
            load_manifest(p, repo_root=tmp_path)

    def test_unknown_field_rejected(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["surprise"] = True
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="schema validation"):
            load_manifest(p, repo_root=root)

    def test_bad_account_type_rejected(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["accounts"][0]["account_type"] = "margin"
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="schema validation"):
            load_manifest(p, repo_root=root)

    def test_template_path_missing_on_disk(self, tmp_path: Path) -> None:
        # repo root WITHOUT the template folder
        d = _valid_manifest_dict()
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="Template path does not exist"):
            load_manifest(p, repo_root=tmp_path)

    def test_instance_unknown_strategy(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["instances"][0]["strategy_id"] = "ghost"
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="unknown strategy_id"):
            load_manifest(p, repo_root=root)

    def test_instance_undeclared_account(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["instances"][0]["account_id"] = "ic_demo_9"
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="undeclared account_id"):
            load_manifest(p, repo_root=root)

    def test_duplicate_instance(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["instances"].append(
            {
                "strategy_id": "v2-btc-simpel",
                "account_id": "ic_demo_5",
                "run_tag": "v10",
                "overrides": {},
            }
        )
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="Duplicate instance"):
            load_manifest(p, repo_root=root)

    def test_duplicate_account(self, tmp_path: Path) -> None:
        root = _fake_repo(tmp_path, ["v2-btc-simpel"])
        d = _valid_manifest_dict()
        d["accounts"].append(
            {"account_id": "ic_demo_5", "broker": "ic_markets", "account_type": "paper"}
        )
        p = _write(tmp_path / "manifest.json", d)
        with pytest.raises(ManifestError, match="Duplicate account_id"):
            load_manifest(p, repo_root=root)


class TestRealManifest:
    def test_repo_manifest_loads(self) -> None:
        """The actual desk/deployment/manifest.json must be valid against the
        real repo (templates exist, accounts declared). Infers repo root.
        """
        repo_root = Path(__file__).resolve().parents[5]
        manifest_path = repo_root / "desk" / "deployment" / "manifest.json"
        if not manifest_path.is_file():
            pytest.skip("repo manifest not present")
        m = load_manifest(manifest_path)
        assert "v2-btc-simpel" in m.templates
        assert {"ic_demo_5", "ic_demo_6"} <= m.account_ids()
