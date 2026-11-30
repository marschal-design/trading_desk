"""symbol-catalog module — FTMO tradable instrument resolver.

Doctrine §15.4 (config), MODULES.md (cross-cutting helper).
"""

from .catalog import (
    ASSET_GROUPS,
    GROUP_SYMBOL_PREFIXES,
    Symbol,
    SymbolCatalog,
)
from .ftmo_client import (
    FTMOCalendarResponse,
    FTMOClient,
    FTMOError,
    FTMOEvent,
    FTMOSymbol,
    FTMOSymbolsResponse,
)

__all__ = [
    "ASSET_GROUPS",
    "FTMOCalendarResponse",
    "FTMOClient",
    "FTMOError",
    "FTMOEvent",
    "FTMOSymbol",
    "FTMOSymbolsResponse",
    "GROUP_SYMBOL_PREFIXES",
    "Symbol",
    "SymbolCatalog",
]
