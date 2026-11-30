"""Prod-config DB engine factory for integration tests.

Delegates to the production `db.engines.make_prod_engines` on purpose: tests must
exercise the real boot path (additive repair + versioned migrations), not a lookalike.
An earlier local copy here only ran `create_all`, which meant the whole suite could
pass while the production bootstrap did something else — and every test DB lacked the
`schema_version` rows that production has.

Each `Base` (Platform/Credentials/Journals/Logs/Analytics/Cache) still maps 1:1 to its
own SQLite file, so the cross-DB contract is exercised exactly as in production.
"""

from __future__ import annotations

from db.engines import ProdEngines, make_prod_engines

__all__ = ["ProdEngines", "make_prod_engines"]
