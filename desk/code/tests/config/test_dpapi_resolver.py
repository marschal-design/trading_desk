"""Tests for config.dpapi_resolver — secret reference resolution. Doctrine §15.4."""

from __future__ import annotations

import pytest

from config.dpapi_resolver import (
    DPAPI_REFERENCE_PREFIX,
    contains_dpapi_references,
    resolve_dpapi_references,
)
from errors.taxonomy import ConfigError


# Mock resolver: returns reversed key_name (deterministic, distinct values)
def _mock_resolve(key_name: str) -> str:
    return f"DECRYPTED:{key_name[::-1]}"


class TestContainsDpapiReferences:
    def test_string_with_reference_detected(self) -> None:
        assert contains_dpapi_references("@dpapi:my_key") is True

    def test_plain_string_not_detected(self) -> None:
        assert contains_dpapi_references("plain") is False
        assert contains_dpapi_references("dpapi") is False  # no @ prefix
        assert contains_dpapi_references("@other:thing") is False

    def test_dict_with_nested_reference(self) -> None:
        assert contains_dpapi_references({"a": 1, "b": {"c": "@dpapi:secret"}}) is True

    def test_dict_without_references(self) -> None:
        assert contains_dpapi_references({"a": 1, "b": "plain"}) is False

    def test_list_with_reference(self) -> None:
        assert contains_dpapi_references([1, "plain", "@dpapi:k"]) is True

    def test_scalar_passthrough(self) -> None:
        assert contains_dpapi_references(42) is False
        assert contains_dpapi_references(True) is False
        assert contains_dpapi_references(None) is False


class TestResolveDpapiReferences:
    def test_string_reference_replaced(self) -> None:
        result = resolve_dpapi_references("@dpapi:my_key", _mock_resolve)
        assert result == "DECRYPTED:yek_ym"

    def test_plain_string_unchanged(self) -> None:
        result = resolve_dpapi_references("plain text", _mock_resolve)
        assert result == "plain text"

    def test_dict_walked_recursively(self) -> None:
        cfg = {
            "account_id": "demo-1",
            "login": "@dpapi:mt5_login",
            "password": "@dpapi:mt5_pass",
            "settings": {
                "telegram_token": "@dpapi:tg_bot",
                "verbosity": "info",
            },
        }
        resolved = resolve_dpapi_references(cfg, _mock_resolve)
        assert resolved["account_id"] == "demo-1"
        assert resolved["login"] == "DECRYPTED:nigol_5tm"
        assert resolved["password"] == "DECRYPTED:ssap_5tm"
        assert resolved["settings"]["telegram_token"] == "DECRYPTED:tob_gt"
        assert resolved["settings"]["verbosity"] == "info"

    def test_list_walked(self) -> None:
        result = resolve_dpapi_references(
            ["plain", "@dpapi:k1", {"nested": "@dpapi:k2"}],
            _mock_resolve,
        )
        assert result[0] == "plain"
        assert result[1] == "DECRYPTED:1k"
        assert result[2]["nested"] == "DECRYPTED:2k"

    def test_tuple_preserved_as_tuple(self) -> None:
        result = resolve_dpapi_references(("@dpapi:k1", "plain"), _mock_resolve)
        assert isinstance(result, tuple)
        assert result == ("DECRYPTED:1k", "plain")

    def test_scalars_unchanged(self) -> None:
        assert resolve_dpapi_references(42, _mock_resolve) == 42
        assert resolve_dpapi_references(True, _mock_resolve) is True
        assert resolve_dpapi_references(None, _mock_resolve) is None
        assert resolve_dpapi_references(3.14, _mock_resolve) == 3.14

    def test_original_dict_not_mutated(self) -> None:
        original = {"login": "@dpapi:k1"}
        resolve_dpapi_references(original, _mock_resolve)
        # original still has placeholder
        assert original["login"] == "@dpapi:k1"

    def test_empty_reference_raises(self) -> None:
        with pytest.raises(ConfigError):
            resolve_dpapi_references("@dpapi:", _mock_resolve)

    def test_resolver_propagates_exception(self) -> None:
        def failing_resolver(key: str) -> str:
            raise KeyError(f"no such key: {key}")

        with pytest.raises(KeyError):
            resolve_dpapi_references("@dpapi:missing", failing_resolver)


class TestPrefix:
    def test_prefix_constant(self) -> None:
        assert DPAPI_REFERENCE_PREFIX == "@dpapi:"
