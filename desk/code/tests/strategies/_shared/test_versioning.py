"""Tests for _shared/_versioning.py + _version.py.

Validates the versioning machinery itself + cross-checks that each built
helper's `__version__` matches the registry.
"""

from __future__ import annotations

import pytest
from strategies._shared import (
    SHARED_LIBRARY_VERSIONS,
    UnknownHelperError,
    VersionMismatchError,
    validate_min_versions,
)
from strategies._shared._versioning import parse_semver

# ---------- parse_semver ----------


class TestParseSemver:
    def test_basic(self) -> None:
        assert parse_semver("1.0.0") == (1, 0, 0)
        assert parse_semver("2.5.13") == (2, 5, 13)
        assert parse_semver("0.0.1") == (0, 0, 1)

    def test_strips_suffix(self) -> None:
        assert parse_semver("1.0.0-deprecated") == (1, 0, 0)
        assert parse_semver("2.3.4-rc1") == (2, 3, 4)

    def test_rejects_malformed(self) -> None:
        with pytest.raises(ValueError):
            parse_semver("1.0")
        with pytest.raises(ValueError):
            parse_semver("1.0.0.0")
        with pytest.raises(ValueError):
            parse_semver("1.x.0")


# ---------- validate_min_versions ----------


class TestValidateMinVersions:
    def test_empty_deps_no_op(self) -> None:
        validate_min_versions([])  # no exception

    def test_matching_version_passes(self) -> None:
        validate_min_versions([{"module": "bar_utils", "min_version": "1.0.0"}])

    def test_installed_higher_than_required_passes(self) -> None:
        # bar_utils installed 1.0.0 — strategy requires >= 0.5.0
        validate_min_versions([{"module": "bar_utils", "min_version": "0.5.0"}])

    def test_unknown_helper_rejected(self) -> None:
        with pytest.raises(UnknownHelperError) as exc:
            validate_min_versions([{"module": "nonexistent", "min_version": "1.0.0"}])
        assert "nonexistent" in str(exc.value)

    def test_too_old_version_rejected(self) -> None:
        with pytest.raises(VersionMismatchError) as exc:
            validate_min_versions([{"module": "bar_utils", "min_version": "2.0.0"}])
        assert "bar_utils" in str(exc.value)
        assert "2.0.0" in str(exc.value)

    def test_missing_module_field_rejected(self) -> None:
        with pytest.raises(ValueError):
            validate_min_versions([{"min_version": "1.0.0"}])

    def test_missing_min_version_field_rejected(self) -> None:
        with pytest.raises(ValueError):
            validate_min_versions([{"module": "bar_utils"}])

    def test_multiple_deps_all_validated(self) -> None:
        validate_min_versions(
            [
                {"module": "bar_utils", "min_version": "1.0.0"},
                {"module": "atr_helper", "min_version": "1.0.0"},
            ]
        )
        # Now poison the second one — should still raise
        with pytest.raises(VersionMismatchError):
            validate_min_versions(
                [
                    {"module": "bar_utils", "min_version": "1.0.0"},
                    {"module": "atr_helper", "min_version": "99.0.0"},
                ]
            )


# ---------- Cross-check: each helper's __version__ matches registry ----------


class TestRegistryConsistency:
    """Catches drift between a helper's __init__.py and the central registry.

    Phase 7+ — parametrized so every helper added to SHARED_LIBRARY_VERSIONS
    is automatically checked. No need to remember to add a per-helper test
    when shipping a new sub-phase: if it's in the registry, this test
    imports it and asserts __version__ matches.
    """

    @pytest.mark.parametrize("helper_name", sorted(SHARED_LIBRARY_VERSIONS.keys()))
    def test_helper_version_matches_registry(self, helper_name: str) -> None:
        import importlib

        mod = importlib.import_module(f"strategies._shared.{helper_name}")
        assert mod.__version__ == SHARED_LIBRARY_VERSIONS[helper_name], (
            f"{helper_name}.__version__={mod.__version__!r} but "
            f"SHARED_LIBRARY_VERSIONS[{helper_name!r}]={SHARED_LIBRARY_VERSIONS[helper_name]!r}"
        )

    def test_registry_has_expected_helpers_7a_7f(self) -> None:
        """Sub-phases 7a/7b/7f: 22 helpers in registry.
        Update this assertion as later sub-phases add more entries.
        """
        expected = {
            # 7a — foundational utilities (5)
            "bar_utils",
            "timeframe_utils",
            "candle_pattern_utils",
            "risk_calculator",
            "atr_helper",
            # 7b — V17-critical (6)
            "swing_tracker",
            "bos_detector",
            "fvg_detector",
            "liquidity_sweep_detector",
            "htf_bias_calculator",
            "partial_exit_helper",
            # 7f — remaining (11)
            "time_in_trade_tracker",
            "correlation_check",
            "order_block_detector",
            "killzone_filter",
            "session_filter",
            "adx_filter",
            "anchored_vwap",
            "rsi_divergence_detector",
            "volume_profile",
            "trailing_stop",
            "pyramid_mechanics",
        }
        assert set(SHARED_LIBRARY_VERSIONS.keys()) == expected
