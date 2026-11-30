"""@dpapi:<name> reference resolution. Doctrine §15.4.

Secrets are NEVER stored in JSON config. Config files contain references
of the form "@dpapi:<key_name>" which the resolver walks at runtime to
fetch the decrypted value from credentials.db (DPAPI-encrypted on Windows).

Resolved config exists ONLY in memory. The unresolved config (with
"@dpapi:" placeholders intact) is what gets audited and stored.

Note: this resolver is the integration point. The actual DPAPI
encrypt/decrypt lives in security/dpapi.py.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from errors.taxonomy import ConfigError

DPAPI_REFERENCE_PREFIX = "@dpapi:"


class UnresolvedSecretError(ConfigError):
    """A @dpapi: reference points to a key not present in credentials.db."""


def contains_dpapi_references(value: Any) -> bool:
    """Recursively scan a value for any @dpapi:<name> string."""
    if isinstance(value, str):
        return value.startswith(DPAPI_REFERENCE_PREFIX)
    if isinstance(value, dict):
        return any(contains_dpapi_references(v) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(contains_dpapi_references(item) for item in value)
    return False


def resolve_dpapi_references(
    value: Any,
    resolver: Callable[[str], str],
) -> Any:
    """Walk value and replace each @dpapi:<name> with resolver(name).

    Args:
      value: arbitrary nested structure (dict / list / scalar)
      resolver: callable str → str. Given the bare key_name (without
        "@dpapi:" prefix), returns the decrypted secret value.
        Should raise UnresolvedSecretError if not found.

    Returns:
      A new structure with references replaced. Original is not mutated.

    Notes:
      - Resolved structure must NEVER be written back to disk or audit.
      - Use this once at instance startup, then keep result in-memory only.
    """
    if isinstance(value, str):
        if value.startswith(DPAPI_REFERENCE_PREFIX):
            key_name = value[len(DPAPI_REFERENCE_PREFIX) :]
            if not key_name:
                raise ConfigError(
                    "Empty @dpapi: reference (no key name after prefix)",
                    context={"raw": value},
                )
            return resolver(key_name)
        return value
    if isinstance(value, dict):
        return {k: resolve_dpapi_references(v, resolver) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_dpapi_references(item, resolver) for item in value]
    if isinstance(value, tuple):
        return tuple(resolve_dpapi_references(item, resolver) for item in value)
    # Scalars (int, float, bool, None, etc.) pass through unchanged
    return value
