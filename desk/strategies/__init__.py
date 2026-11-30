"""desk/strategies/ — strategy templates + shared library.

This directory holds:
  - One subdirectory per strategy template (e.g. `sol_liquidity_sweep_reversion/`)
  - `_shared/` — central shared library imported by all templates
  - `_archive/` — deprecated templates kept for reference / rollback

Strategy templates import from `strategies._shared.<helper>`. See
`desk/code/docs/SHARED_LIBRARY_GUIDE.md` for the central package architecture
and versioning rules.
"""
