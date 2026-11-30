# desk/strategies/

Strategy template registry. Each subfolder = one strategy template that the platform can clone into runtime instances under `desk/instances/`.

## Layout

```
desk/strategies/
├── _shared/              ← shared library (signal detectors, mechanics, filters)
├── _archive/             ← deprecated templates, read-only
└── <strategy_id>/
    ├── module.json       ← metadata + interface version + magic
    ├── default_config.json   ← bucket A locked + bucket B defaults
    ├── strategy.py       ← StrategyBase subclass — 7-method interface
    ├── README.md
    ├── signal/
    ├── execution/
    ├── tests/
    └── docs/
        ├── BACKTEST_RESULTS.md
        ├── DEPLOYMENT_NOTES.md
        └── SKILL.md
```

Detailed contract: `desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md` §1-10.

## Phase 4 status

- No production strategies registered yet.
- Test fixture lives in `desk/code/tests/fixtures/dummy_strategy/`.
- AUDUSD Asia pilot port scheduled for Phase 7 (per `desk/BUILD_ORDER.md`).
