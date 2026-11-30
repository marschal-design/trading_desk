"""desk/strategies/_shared — central shared library for strategy templates.

Every helper lives in its own subdirectory with:
  - `__init__.py` with `__version__: str` + re-exports of the public API
  - `core.py` (or more) with the implementation
  - Tests live at `desk/code/tests/strategies/_shared/<helper>/test_<helper>.py`
    (centralized — pytest discovery + consistency with rest of project)

The canonical version registry is `_version.py::SHARED_LIBRARY_VERSIONS`.
Strategies pin minimum versions in `module.json.shared_library_deps`.
TemplateLoader validates against the registry at load time and refuses
templates whose declared `min_version` exceeds the installed version.

See `desk/code/docs/SHARED_LIBRARY_GUIDE.md` for full architecture +
versioning rules + helper catalog.
"""

from ._version import SHARED_LIBRARY_VERSIONS
from ._versioning import (
    UnknownHelperError,
    VersionMismatchError,
    validate_min_versions,
)

__all__ = [
    "SHARED_LIBRARY_VERSIONS",
    "VersionMismatchError",
    "UnknownHelperError",
    "validate_min_versions",
]
