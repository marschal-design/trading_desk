# Adding your own strategy

A strategy template is a folder. Importing it is a copy and a button — no restart, no
reinstall.

For the full contract (folder layout, `module.json`, `default_config.json`, the strategy
interface, tests), read
[STRATEGY_TEMPLATE_GUIDE.md](../desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md). This page is
the operational path.

## 1. Find the folder the brain reads

Cockpit → **Strategies → Strategy templates** shows the exact absolute path. By default it
is `<project>/desk/strategies`.

If your folder is somewhere else, the platform cannot see it. That is the first thing to
check when "my strategy is not there".

## 2. Drop the template in

A minimal template is three files:

```
desk/strategies/my-setup/
├── module.json            # identity: name, magic_base, template_version, instruments
├── default_config.json    # bucket A (locked) + bucket B (per-instance) + template_extras
└── strategy.py            # the StrategyBase subclass
```

Copy the folder in as-is. If the strategy imports helpers from `_shared/` they must exist;
if it needs a `vendor/` folder, it comes along with the copy.

## What ships as an example

Two templates are included as worked examples — read them before writing your own:

| Template | What it shows | Start with |
|---|---|---|
| `v2-btc-simpel` | one template, seven configurations as instance overrides; break-of-structure entry with a Fib + Order Block confirmation | `docs/README.md`, then `docs/BACKTEST_RESULTS.md` for what reconciliation actually proved |
| `v17-sol-liquidity-sweep-reversion` | a multi-timeframe state machine with a partial take-profit and a break-even move | `docs/README.md`, then `docs/BACKTEST_RESULTS.md` for the honest reconciliation story |

Both are research examples, not a track record — the second one documents a lookahead bug
found in its own research baseline, which is the sort of thing you want to read before
trusting any backtest.

## 3. Rescan — no restart

Press **Rescan folder** in the same panel. The running brain re-reads the directory,
re-registers what loads, and swaps its spawn catalogue in place. The answer tells you what
changed:

- `added` — new template ids, ready to spawn;
- `removed` — folders that disappeared;
- `problems` — folders that did not load, with a one-line reason.

Existing instances keep running through a rescan. That is the point of doing it this way.

## 4. Spawn an instance

**Spawn instance** on the same page: pick the strategy, the account, a run tag, optionally
overrides from bucket B. One instance = one strategy on one account, with its own folder,
magic number and `state.json`.

An instance starts in whatever state the account implies. On paper it fills from the next
bar; on demo/live the bridge arms it, then sends real orders.

## 5. Watch it where it makes sense

- **Strategies** shows the instance, its risk %, and start/pause/resume/stop/remove.
- **Demo / Live** shows fills and equity for that account.
- **Analytics** shows performance per instance and per strategy, next to the research
  baseline recorded in the template.

Analytics only describes **deployed instances that have traded**. A template you imported
but never spawned has no row there — an empty table tells you how many templates are ready
and that spawning is the next step.

## When a template does not show up

The platform never drops a template silently. In this order:

1. **Wrong directory** — compare with the path the cockpit shows.
2. **Invalid file** — bad JSON, a key the schema does not allow, an unsupported interface
   version. The cockpit lists the folder and the reason; the brain log has the raw error.
3. **Not rescanned** — press **Rescan folder** after fixing.

A JSON typo is the most common: unknown top-level keys are rejected on purpose, so a
misspelled `bucket_b_overrideable` is an error instead of a silently ignored setting. A
template that needs its own top-level block (a mode selector, an overlay) declares it under
`template_extras`.

## Config: what you can and cannot change

- **Bucket B** (`risk_per_trade_pct`, `max_concurrent_positions`, and whatever the template
  exposes) is per-instance and editable from the cockpit.
- **Bucket A** is locked into the template: it is what was validated. Changing it means a
  new template version, not an override.
- `template_extras` is available to the strategy at runtime and not user-tunable.

## Before you trust a template with money

1. Run it on paper and let it reach a sample size you consider meaningful.
2. Move it to a demo account — real fills, real slippage, real rejections.
3. Only then put it on a funded account, with the platform's risk limits intact.

The gate will refuse orders it must refuse; it will never tell you a strategy is good.
That judgement is yours.
