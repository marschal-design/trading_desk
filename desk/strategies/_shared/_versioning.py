"""Version validation for shared library dependency declarations.

Strategies declare their required helpers in `module.json.shared_library_deps`:

    "shared_library_deps": [
      {"module": "bos_detector",  "min_version": "1.0.0"},
      {"module": "fvg_detector",  "min_version": "1.0.0"}
    ]

TemplateLoader calls `validate_min_versions(deps)` at load time. The function
raises if any declared helper is unknown OR if the installed version is older
than the declared minimum.

Semver comparison: MAJOR.MINOR.PATCH parsed as tuple of ints, compared
lexicographically. Pre-release / build metadata suffixes are NOT supported
(strict numeric semver). Adding "1.0.0-deprecated" suffix marks a helper for
removal but still parses the leading "1.0.0".
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypedDict

from ._version import SHARED_LIBRARY_VERSIONS


class UnknownHelperError(ValueError):
    """Raised when a strategy declares a dependency on a helper that does not
    exist in `SHARED_LIBRARY_VERSIONS`. Likely causes: typo in module.json,
    helper not yet built, helper archived (move to `_archive/`).
    """


class VersionMismatchError(ValueError):
    """Raised when a strategy declares `min_version` that exceeds the version
    actually installed for that helper.
    """


class SharedLibraryDep(TypedDict):
    """Shape of one entry in `module.json.shared_library_deps`."""

    module: str
    min_version: str


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse "MAJOR.MINOR.PATCH" (optionally with -suffix) into (M, m, p).

    Suffix like "-deprecated" is stripped before parsing. Raises ValueError
    on malformed input.
    """
    # Strip pre-release / build suffix (everything after "-")
    core = version.split("-", 1)[0].strip()
    parts = core.split(".")
    if len(parts) != 3:
        raise ValueError(f"Invalid semver '{version}': expected MAJOR.MINOR.PATCH")
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError as e:
        raise ValueError(f"Invalid semver '{version}': non-integer component") from e


def validate_min_versions(deps: Iterable[SharedLibraryDep]) -> None:
    """Validate every declared dependency against `SHARED_LIBRARY_VERSIONS`.

    Raises:
        UnknownHelperError: declared helper not in registry
        VersionMismatchError: installed version < declared min_version

    Args:
        deps: iterable of `{"module": str, "min_version": str}` dicts (e.g.
              the `shared_library_deps` list from module.json). Empty iterable
              is OK (no-op — strategy doesn't use shared library).
    """
    for dep in deps:
        name = dep.get("module")
        min_version = dep.get("min_version")
        if not name or not min_version:
            raise ValueError(
                f"Invalid shared_library_deps entry: {dep!r}. Expected"
                " {'module': str, 'min_version': str}."
            )
        installed = SHARED_LIBRARY_VERSIONS.get(name)
        if installed is None:
            raise UnknownHelperError(
                f"Strategy declares shared helper '{name}' but it is not in"
                f" SHARED_LIBRARY_VERSIONS. Check for typos, ensure the helper"
                f" is built, or remove the dependency."
            )
        if parse_semver(installed) < parse_semver(min_version):
            raise VersionMismatchError(
                f"Shared helper '{name}': installed {installed} < required"
                f" min_version {min_version}. Either bump the helper version"
                f" or downgrade the strategy's min_version requirement."
            )
