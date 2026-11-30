"""V17 config schema + bucket_a lock + bucket_b merge validation + 4 docs structure check.

Validates per STRATEGY_TEMPLATE_GUIDE §6.6:
  - All 4 docs exist
  - README.md has sections: thesis, validation, links
  - BACKTEST_RESULTS has sections: method, metrics, sample_size, dates
  - DEPLOYMENT_NOTES has sections: kill_switches, news_handling, account_types
  - SKILL has sections: thesis, mechanics, decision_authority

Section presence is detected via case-insensitive H2 header match where the
canonical name (e.g. "kill_switches") tolerates spaces and underscores.
"""

from __future__ import annotations

import json
from pathlib import Path

from v17_strategy import V17SolLiquiditySweepReversion

TEMPLATE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = TEMPLATE_DIR / "default_config.json"
DOCS_DIR = TEMPLATE_DIR / "docs"


def _has_section(md_text: str, canonical_name: str) -> bool:
    """Case-insensitive H2 header presence check tolerating spaces / underscores.
    e.g. canonical "sample_size" matches "## Sample size", "## sample_size", etc.
    """
    canon = canonical_name.replace("_", " ").lower()
    for line in md_text.splitlines():
        line = line.strip()
        if not line.startswith("## "):
            continue
        header_text = line[3:].strip().lower()
        # Normalize underscores in headers to spaces for matching
        normalized = header_text.replace("_", " ")
        if canon in normalized:
            return True
    return False


class TestDefaultConfig:
    def test_default_config_loads(self) -> None:
        cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        assert cfg["schema_version"] == 1

    def test_v17_ship_config_present(self) -> None:
        cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        a = cfg["bucket_a_locked"]
        assert a["htf_bias_mode"] == "allow_flat"
        assert a["loss_cap_r"] == -1.5
        assert a["skip_hours_utc"] == [6, 12, 23]

    def test_helper_params_present(self) -> None:
        cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        a = cfg["bucket_a_locked"]
        for key in (
            "swing_n_1h", "swing_n_5m", "atr_period", "htf_bias_ema_period",
            "htf_bias_slope_lookback", "sweep_lookback_bars_1h",
            "sweep_min_atr_frac", "sweep_close_back_window",
            "fvg_ob_overlap_frac", "fvg_min_height_atr_frac",
            "fvg_window_after_sweep", "bs_window_after_fvg_5m",
            "bs_displacement_min_atr_5m", "sl_buffer_atr_5m",
            "ap1_min_body_beyond_frac", "ap2_max_range_vs_atr",
            "min_tp1_rr", "cooldown_bars_5m", "target_lookback_1h",
            "target_lookback_4h", "partial_fraction_tp1", "fallback_tp2_rr",
        ):
            assert key in a, f"bucket_a_locked missing key: {key}"

    def test_bucket_b_defaults(self) -> None:
        cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        b = cfg["bucket_b_overrideable"]
        assert b["risk_per_trade_pct"] == 1.0
        assert b["max_concurrent_positions"] == 1

    def test_claude_consults_disabled(self) -> None:
        cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        c = cfg["claude_consults"]
        assert c["pre_trade"]["enabled"] is False
        assert c["active_trade"]["enabled"] is False


class TestUpdateConfig:
    def test_bucket_a_keys_rejected(self, tmp_path: Path) -> None:
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        # Attempt to mutate research-locked param
        accepted = strat.update_config({"htf_bias_mode": "strict"})
        assert accepted is False
        assert strat._locked["htf_bias_mode"] == "allow_flat"  # unchanged

    def test_bucket_a_loss_cap_rejected(self, tmp_path: Path) -> None:
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        assert strat.update_config({"loss_cap_r": -2.0}) is False
        assert strat._locked["loss_cap_r"] == -1.5

    def test_bucket_b_risk_merged(self, tmp_path: Path) -> None:
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        assert strat.update_config({"risk_per_trade_pct": 0.5}) is True
        assert strat._overrideable["risk_per_trade_pct"] == 0.5

    def test_mixed_update_rejects_any_locked(self, tmp_path: Path) -> None:
        """If ANY bucket_a key in diff → reject the whole thing (don't half-apply)."""
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        original_risk = strat._overrideable["risk_per_trade_pct"]
        accepted = strat.update_config({
            "risk_per_trade_pct": 0.5,   # bucket_b, would be OK alone
            "skip_hours_utc": [0, 1],    # bucket_a, locked
        })
        assert accepted is False
        # bucket_b should NOT have been partially applied
        assert strat._overrideable["risk_per_trade_pct"] == original_risk


# ---------- 4 docs structure (STRATEGY_TEMPLATE_GUIDE §6.6) ----------


class TestDocsExist:
    """All 4 mandatory docs must exist at docs/<NAME>.md."""

    def test_readme_exists(self) -> None:
        assert (DOCS_DIR / "README.md").is_file()

    def test_backtest_results_exists(self) -> None:
        assert (DOCS_DIR / "BACKTEST_RESULTS.md").is_file()

    def test_deployment_notes_exists(self) -> None:
        assert (DOCS_DIR / "DEPLOYMENT_NOTES.md").is_file()

    def test_skill_exists(self) -> None:
        assert (DOCS_DIR / "SKILL.md").is_file()


class TestReadmeStructure:
    def test_readme_has_required_sections(self) -> None:
        md = (DOCS_DIR / "README.md").read_text(encoding="utf-8")
        for section in ("thesis", "validation", "links"):
            assert _has_section(md, section), f"README.md missing '## {section}' section"


class TestBacktestResultsStructure:
    def test_backtest_has_required_sections(self) -> None:
        md = (DOCS_DIR / "BACKTEST_RESULTS.md").read_text(encoding="utf-8")
        for section in ("method", "metrics", "sample_size", "dates"):
            assert _has_section(md, section), (
                f"BACKTEST_RESULTS.md missing '## {section}' section"
            )


class TestDeploymentNotesStructure:
    def test_deployment_has_required_sections(self) -> None:
        md = (DOCS_DIR / "DEPLOYMENT_NOTES.md").read_text(encoding="utf-8")
        for section in ("kill_switches", "news_handling", "account_types"):
            assert _has_section(md, section), (
                f"DEPLOYMENT_NOTES.md missing '## {section}' section"
            )


class TestSkillStructure:
    def test_skill_has_required_sections(self) -> None:
        md = (DOCS_DIR / "SKILL.md").read_text(encoding="utf-8")
        for section in ("thesis", "mechanics", "decision_authority"):
            assert _has_section(md, section), f"SKILL.md missing '## {section}' section"

    def test_skill_points_at_its_own_docs(self) -> None:
        """The SKILL.md must be self-contained: it may not point at private material."""
        md = (DOCS_DIR / "SKILL.md").read_text(encoding="utf-8")
        for target in ("README.md", "BACKTEST_RESULTS.md", "DEPLOYMENT_NOTES.md"):
            assert target in md, f"SKILL.md should point at {target}"
        assert "research/" not in md, "SKILL.md must not reference the private research tree"
