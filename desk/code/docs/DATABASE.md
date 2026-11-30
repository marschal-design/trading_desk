# Database — Specifications

Canonical spec for the platform's data layer: six SQLite files in WAL mode, managed
through the SQLAlchemy ORM.

**Migration policy (updated 2026-11-23)**: every database is versioned by
`db/migrations.py`. On boot, `make_prod_engines` runs, per file, in this order:

1. `create_all` — add missing **tables** (idempotent);
2. `ensure_columns` — add missing **columns** (additive, idempotent);
3. pending **steps** — named, ordered, one transaction each;
4. **stamp** — the version only moves after its step committed.

Two tables belong to that layer (never to a model): `schema_version` (one row per
file: which version, when) and `schema_migrations` (one row per applied step — the
audit trail of a user's upgrade). Baseline is **v1** = "what `create_all` +
`ensure_columns` produce".

Why not Alembic (as originally planned): the platform has six independent SQLite
files with no cross-DB foreign keys, so a full autogenerate/generate workflow costs
more than it protects. What was actually missing from the additive pass was never
"generate a diff" but "remember what this file has been through, and have a place to
put a rename/backfill/drop". That is what this layer provides, in ~150 lines and
without a second source of truth.

**Adding a schema change.** Add a `Step(version=next, name="…", run=fn)` to that
database's `SchemaSpec` in `db/migrations.py`. Versions must be consecutive from v2;
`SchemaSpec` refuses gaps. A step runs once, inside a transaction, and a failing step
leaves the file at its old version (retry is safe). If a step needs a new column, the
additive pass has already added it — that is why the order above matters.

**Status of Alembic**: `alembic/env.py` + `alembic.ini` still exist as scaffolding and
are unused; `alembic/versions` is empty and excluded from lint. Treat them as dead
weight until a real need appears.

**Money is stored as integer micro-units (v2, 2026-11-30).** SQLite has no `DECIMAL`, so
a `Float` column was a binary float and `SUM(pnl_usd)` over thousands of trades drifted.
Every USD column (trade/leg PnL, commissions, costs, account balance/equity/peaks,
margin, `accounts.initial_balance_usd`) now uses `db.types.UsdMicros`: `INTEGER`
micro-units on disk, `float` in Python. Reads and writes are unchanged; aggregation in
SQL is exact and `func.sum()` still returns money (the type comes from the column, not
from the `0.0` literal). Micro-units rather than cents so broker commissions and swap
keep their precision.

That conversion is schema step **v2** on `platform`, `journals` and `analytics`. It
rebuilds the affected tables, because SQLite cannot change a column's type: rows are
read raw, the table is dropped and recreated from the model, and the rows go back in
multiplied by 10^6 — with **foreign keys off** (a child table like `legs` references
`trades`, so dropping the parent otherwise fails) and a `PRAGMA foreign_key_check`
before commit, so a bad rebuild rolls back and leaves the file as it was. Ratios,
prices, lots and percentages stay `Float`.

**Where the databases live.** Four historical locations exist
(`desk/code/desk-data`, `desk/state/operator_dbs`, `desk/state/dbs`,
`desk/instances`). `db/roots.py` inventories all of them, and the brain logs a warning
at boot when the root it is using is empty while another one has data.
`desk.ps1 doctor` prints the same picture on demand.

**Last updated**: 2026-11-30
**Document version**: 1.2 (v2 money columns as integer micro-units; migration rebuild + FK handling)

---

## 1. Overview

| Database | Doel | Write volume | Trim policy |
|---|---|---|---|
| `platform.db` | Config, accounts, strategy registry, instances | Low | Never |
| `credentials.db` | Encrypted account creds (DPAPI), API tokens | Very low | Never |
| `journals.db` | Trade history, legs, current positions | Moderate | Trades NEVER trimmed |
| `logs.db` | Events, audit trail, user actions | High (peak 100-500/sec) | 90d hot / 90-365d aggregated / >365d archived. Audit NEVER trimmed. |
| `analytics.db` | Equity snapshots, metric summaries, correlations | Moderate (batched) | 90d hot / older aggregated |
| `cache.db` | Candles, news cache, rebuildable | High reads, mid writes | Rolling 2GB cap |

**Connection strategy**: SQLAlchemy ORM, per-winglet eigen connections, WAL mode enables concurrent reads + serialized writes met busy_timeout backoff.

**Total disk steady-state estimate**: ~3-5 GB voor active platform. Backups +5GB max. 

---

## 2. Schema per database (high-level)

### `platform.db`

```
accounts
├── account_id, broker, type (paper/demo/live), login, server, mt5_path, status
└── daily_dd_budget_pct

strategies
├── strategy_id, name, magic_base, template_path, version, enabled
│   (Phase 9 D2: magic_base = per-template FAMILY base, UNIQUE. NOT a live order tag.)

instances
├── instance_id, strategy_id, account_id, run_tag, magic, instance_path, created_at, status
│   (Phase 9 D2: magic = UNIQUE per-instance broker tag, allocated from the family
│    band around the template's magic_base; this is what tags live MT5 orders so
│    multiple configs of one template on one account stay attributable. instance_id's
│    2nd segment is the stable magic_base, NOT this magic.)

instance_overrides           ← bucket B params per instance (UX_SPEC § 7)
├── instance_id, param_key, param_value

system_state                 ← key/value voor crisis flag, app state, last_backup_time
├── key, value, updated_at

schema_versions              ← Alembic
└── version_id, version_number, applied_at, description, checksum
```

### `credentials.db`

```
credentials                  ← DPAPI-encrypted blobs
├── credential_id, key_name, encrypted_blob (Windows DPAPI), created_at, last_used

schema_versions
```

### `journals.db`

```
trades                       ← denormalized account_type voor fast filtering
├── trade_id, instance_id, account_id, account_type, magic
├── instrument, direction, order_type (sub-7h, default "market")
├── entry_time, entry_price, entry_size
├── stop_price, target_price, exit_time, exit_price, exit_reason
├── r_multiple, pnl_currency, pnl_amount, pnl_pct_account, status
├── created_at, last_updated
├── entry_signal_id, closing_only_at_entry
└── news_window_active, correlation_warnings

legs                         ← pyramid multi-leg trades
├── leg_id, trade_id, leg_number, fill_time, size, price, type (initial/add1/add2)

positions                    ← real-time mirror van broker open posities
├── position_id (broker ticket), trade_id, account_id, instrument, direction
├── size_current, entry_price_avg, current_price, unrealized_pnl, last_synced

pending_orders               ← sub-7h: non-MARKET pending orders for crash recovery
├── order_id (PK, "po_<instance_id>_<ticket_id>"), ticket_id, instance_id, account_id, magic
├── instrument, direction, lots, stop_price, target_price (post-fill SL/TP)
├── order_type ("buy_limit"|"sell_limit"|"buy_stop"|"sell_stop")
├── limit_price (nullable), stop_trigger_price (nullable), expires_after_bars (nullable)
├── queued_at, bars_seen_since_queue, triggered_at_bar_time (nullable)
├── max_bars_in_trade (nullable)
├── status ("pending" | "triggered" — triggered = STOP awaiting next-bar fill)
├── created_at, last_updated
└── INDEX (instance_id, status) for recovery scan filter

schema_versions
```

**`pending_orders` lifecycle**: paper-trader INSERTs on `_handle_signal` for non-MARKET orders. UPDATE on STOP trigger transition (status pending→triggered) and on `modify_order_request` field mutations. DELETE on fill (in the SAME Session as the Trade INSERT for atomicity), cancel, expire, or news_cancel. On winglet restart, `_recover_pending_orders` rebuilds the in-memory queue + ratchets `next_ticket`. MARKET orders are NOT persisted (transient, acceptable loss on restart). Schema lives in code via `JournalsBase.metadata.create_all()` — no Alembic version files (matches existing project pattern for all journals models).

### `logs.db`

```
events                       ← high-volume, tier-trim 90d/365d
├── event_id, timestamp, source_module, severity, event_type, message, context_json
├── strategy_name              ← denormalized: 'xau-pyramid' or NULL
├── account_id                 ← denormalized: 'demo2' or NULL
└── correlation_id             ← cross-event tracing (trade_id/consult_id/crisis_id)

events_daily_summary         ← warm tier 90-365d aggregated
├── date, source_module, strategy_name, account_id
├── event_type, severity, count
├── sample_messages, aggregated_context_json
└── PRIMARY KEY (date, source_module, event_type, severity)

user_actions                 ← UI-driven actions
├── action_id, timestamp, user_action, context

audit                        ← NEVER trimmed (compliance)
├── audit_id, timestamp, action, who, what, old_value, new_value

schema_versions
```

**Retention and indexing** for this file are described in §6; the schema here is the contract.

### `analytics.db`

```
equity_snapshots             ← per account, voor equity curves
├── account_id, timestamp, equity, balance, dd_pct

metric_summaries             ← rolling stats per instance
├── instance_id, period, n_trades, win_rate, avg_r, sharpe

correlations                 ← cross-strat per period
├── period_start, instance_a, instance_b, correlation

daily_winglet_summary        ← from heartbeat in-memory tracking, daily flush
├── date, winglet_id
├── uptime_pct, state_changes_count, crashes_count, auto_restarts_count
├── memory_mb (min/max/avg), cpu_pct (min/max/avg)
└── PRIMARY KEY (date, winglet_id)

quote_aggregates             ← sub-7d: per-minute roll-up from quote-importer
├── instrument, minute_utc (PK composite)
├── open_bid, open_ask, avg_spread_pips, max_spread_pips, min_spread_pips
└── sample_count

news_dispatch_events         ← sub-7c: which strategies got which news event
├── id (autoincr), event_id, instance_id, dispatched_at
├── currencies_json, event_name, impact

spread_rejections            ← sub-7e: schema-only, writes deferred to Phase 8 broker-bridge
├── id (autoincr), ticket_id, instrument, max_spread_pips
├── current_spread_pips, quote_age_s, rejected_at, instance_id

margin_rejections            ← sub-7e: schema-only, writes deferred to Phase 8 broker-bridge
├── id (autoincr), ticket_id, instrument, required_margin_usd
├── available_margin_usd, rejected_at, instance_id

schema_versions
```

### `cache.db`

```
candles                      ← rolling, oldest trimmed first
├── instrument, timeframe, timestamp, open, high, low, close, volume

news_events                  ← 90d retention
├── event_id, timestamp, instrument, severity, restricted_flag, source

claude_consult_cache         ← sub-7g: cached Claude pre/active-trade decisions
├── id (autoincr), setup_hash (SHA-256 hex), strategy_id, instance_id
├── decision_approved, decision_reason, decision_confidence, decision_source, latency_ms
├── full_prompt, full_response, setup_payload_json  ← SENSITIVE: lives ONLY here, TTL-evicted
├── created_at, expires_at  (default TTL 1h)
└── INDEX (strategy_id, setup_hash), INDEX (expires_at)

portfolio_sim_runs           ← sub-7i: cached portfolio_simulator results
├── id (autoincr), inputs_hash (SHA-256 hex)
├── n_strategies, n_trades_total, sim_window_start, sim_window_end
├── max_combined_dd_r, aggregate_total_r, aggregate_sharpe, avg_monthly_r
├── result_json  (full per-strategy curves + correlation matrix blob)
├── created_at, expires_at  (default TTL 7 days)
└── INDEX (inputs_hash), INDEX (expires_at)

schema_versions
```

**Phase 7 redaction invariant**: `claude_consult_cache.full_prompt` and `full_response` are the ONLY persistent home for the raw Claude prompt/response text. Audit log entries (`logs.db.audit_log_entries`) reference these consults by `setup_hash` only, under the `CLAUDE_CONSULT` action type. TTL eviction is therefore the privacy boundary: once a cache row expires, no other persistent record of the prompt content exists on the platform.

---

## 3. Cross-cutting patterns

### Cross-database foreign keys: application-level enforcement

SQLite kent geen native cross-file FKs. Strategy_id woont in `platform.db` maar trades referencen het in `journals.db`.

**Aanpak**: SQLAlchemy ORM doet validation in code voor write. Periodic orphan-scan via `claude-cli-admin` audit role. Geen ATTACH DATABASE (lock-coupling negeert hele doel van splitsing).

### State.json vs database boundary

Per instance folder: `state.json` = canonical "current snapshot" voor live runtime. Database = append-only history voor audit/analytics.

**Atomic write pattern** voor state.json (anti-corruption):
```python
import json, os, tempfile


def save_state_atomic(state, path):
    d = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=d, delete=False) as tmp:
        json.dump(state, tmp, indent=2)
        tmp_path = tmp.name
    os.replace(tmp_path, path)
```

Plus `state.prev.json` als fallback bij corruption. Cascade: try main → try prev → rebuild from journals.db.

**Update frequency**: trade-events + heartbeat elke 30s.
**Size cap**: soft warning bij >100KB.

### Crisis dead-man's-switch via credentials gate

`crisis-module` schrijft `crisis.lock` op disk. `credential-manager` checkt deze flag bij ELKE `get_credential()` call → DENIED als flag set. Modules die restarten kunnen geen credentials krijgen → kunnen niet handelen. Werkt zelfs als crisis-module zelf crashed.

Clear van flag: dual-confirm UI (`type RESUME`) OR direct file deletion (debug escape hatch). Beide gelogd in audit table.

---

## 4. WAL + PRAGMA config

Standard recipe voor alle 6 databases bij connection setup:

```sql
PRAGMA journal_mode = WAL          -- Write-Ahead Logging
PRAGMA synchronous = NORMAL        -- Balance speed/safety
PRAGMA busy_timeout = 5000         -- Wait 5s on lock before failing
PRAGMA cache_size = -64000         -- 64MB cache per connection
PRAGMA foreign_keys = ON           -- Enforce within-db FKs
PRAGMA temp_store = MEMORY         -- Temp tables in RAM
```

### Per-database overrides

**`cache.db`**:
```sql
PRAGMA synchronous = OFF           -- Cache rebuildable, durability not needed
```

**`logs.db`**:
```sql
PRAGMA busy_timeout = 10000        -- 10s tolerant for peak logging
PRAGMA wal_autocheckpoint = 1000   -- Checkpoint frequenter (~4MB)
```

---

## 5. Encryption: Windows DPAPI for credentials

**Why DPAPI**:
- Zero friction (geen extra password naast PIN)
- OS-level binding (user account + machine)
- Standard pattern (VS Code, Brave, Chrome)
- Python integration via `pywin32`

**Concrete**:
```python
import win32crypt

# Encrypt for storage
encrypted_blob = win32crypt.CryptProtectData(creds_json_bytes, None, None, None, None, 0)

# Decrypt on retrieval
_, plaintext = win32crypt.CryptUnprotectData(encrypted_blob, None, None, None, 0)
```

Plaintext **nooit op disk** — alleen in-memory tijdens use.

**Defense-in-depth combo**:
1. DPAPI (file-niveau)
2. PIN op app open (UI access)
3. Dual-confirm voor live actions (`type DEPLOY`)
4. crisis.lock gate (post-crisis lockdown)

---

## 6. Backup strategie

### Mechanisme: SQLite Online Backup API

```python
def backup_database(src_path, dest_path):
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(dest_path)
    src.backup(dst)
    dst.close()
    src.close()
```

Online API is incremental + safe tijdens active writes (WAL checkpoints). Niet `cp file.db backup.db` (corruption risico).

### Folder structuur + retention

```
desk/state/backups/
├── daily/<YYYY-MM-DD>/      ← retentie 7 dagen
├── weekly/<YYYY-Www>/       ← retentie 4 weken (Sunday snapshots)
└── monthly/<YYYY-MM>/       ← retentie 6 maanden (1st-of-month)
```

Per snapshot: alle databases EXCEPT `cache.db` (rebuildable) + `<db root>/instances/*/state.json` files.

### Schedule

- Daily: 03:00 UTC (laagste markt-activiteit)
- Weekly: Sunday 03:30 UTC
- Monthly: 1st of month 04:00 UTC

A desk machine is expected to run continuously, so a backup window exists most days.

### Verification (anti-stille-corruptie)

Wekelijks Sunday 04:00 UTC: open elke recent backup, sanity check (record counts > 0, schema version OK). Bij failure: CRITICAL alert.

### Cloud sync

Not built in. The platform writes plain SQLite files, so any sync you trust (a network
share, `robocopy`, a private git remote) works on them.

### Restore (documented, not automatic)

1. Crisis-mode aan
2. Stop alle winglets
3. Copy snapshot terug naar `desk/state/`
4. Verify state.json files matchen tegen restored DB
5. Restart platform
6. claude-cli-admin audit consistency

---

## 7. Crash recovery

### A) Database crash recovery (automatisch)

WAL mode regelt dit grotendeels zelf:
- Uncommitted transactions → automatic rollback
- Half-written WAL → automatic replay/cleanup
- Worst case: WAL corrupt → restore from latest backup

### B) State.json crash recovery

Atomic write voorkomt half-writes. Fallback cascade:
```
state.json (main)  →  state.prev.json (fallback)  →  rebuild from journals.db + alert
```

### C) Strat winglet boot recovery

```
1. Read state.json (cascade above)
2. Connect MT5 via terminal-manager
3. Get actual broker positions = ground truth
4. Reconcile state.json open_positions vs broker:
   ├─ Match → resume
   ├─ Broker has position niet in state → ORPHAN: alert + halt this instance
   ├─ State has position niet bij broker → was closed during crash: update state, log
   └─ Position size mismatch → incomplete pyramid leg: alert + halt
5. Resume only if consistent
```

### Drift detection — always-on

Elke 60s: terminal-manager polls broker positions per account, compare met state.json van elke instance op die account. Mismatch → CRITICAL alert + auto closing-only mode op betroffen instance.

### Heartbeat-based crash detection

- Heartbeat elke 30s (per strategy interface in ARCHITECTURE.md)
- 90s zonder heartbeat → assume crashed → auto-restart
- Max 3 attempts → mark as Code-Error (NIET PID-Crashed) → freeze + alert
- PID-Crashed = restartable; repeated crashes = code issue, niet auto-restart

---

## 8. Retention policies

| Database / Table | Policy |
|---|---|
| `platform.db` | Never trim |
| `credentials.db` | Never trim |
| `journals.db.trades` | NEVER trim |
| `journals.db.legs` | NEVER trim (linked to trades) |
| `journals.db.positions` | Trim bij position close (move details to trade record) |
| `logs.db.events` | 90d hot, 90-365d aggregated in `events_daily_summary`, >365d archive naar `desk/state/archive/events/<YYYY-MM>/`. Critical events (CRITICAL severity, crash, code_error) NEVER aggregated — moved to audit instead. |
| `logs.db.events_daily_summary` | Warm tier, archived monthly to JSONL.gz at 365d boundary |
| `logs.db.audit` | NEVER trim — compliance + crisis post-mortem |
| `logs.db.user_actions` | Same as events tier |
| `analytics.db.equity_snapshots` | 90d hot, older aggregated to weekly |
| `analytics.db.metric_summaries` | NEVER trim (small volume, valuable) |
| `cache.db` | Rolling 2GB cap, oudste candles eerst getrimd. Houd minimaal 30d voor live instruments. News events: 90d retention. |

### Trim execution

- **Daily aggregation** at **04:30 UTC** (na backup + verification): logs.db hot→warm transition (events 91d-old aggregated, critical events moved to audit).
- **Monthly archival** at **05:00 UTC, 1st of month** (na aggregation): warm-tier 365d-old → JSONL.gz cold storage.
- Other tables (analytics, cache): weekly Sunday 04:30 UTC. Background batch operation, non-blocking, pre/post counts gelogd in audit.

---

## 9. Log flooding protection (4-layer defense)

Module in error loop kan `logs.db` exploderen. Defenses overzicht hieronder.

**Key insight**: heartbeats domineerden naive log volume (~92%). Approach B optimization (in-memory heartbeat tracking + log only on state changes) reduces 50-strat volume from ~155K events/dag naar ~12K events/dag. 90d hot tier ~400 MB ipv ~5 GB. Defenses below blijven van kracht maar zitten ver onder thresholds at deze schaal.



### Layer 1: Per-module per-event rate limit

- Default: max 100 events/sec per module per event_type
- Window: rolling 1-second
- Identical event_type + source within 60s = "log once with count, suppress N more"
- Recorded as: "MODULE X: ERROR Y dropped 47x in last 60s due to rate limit"

### Layer 2: Per-module throughput cap

- Default: max 1000 events/min per module
- Burst: 5000 events/min for 30s allowed
- Sustained beyond cap: WARN + auto-throttle to 100/min until normalized

### Layer 3: Disk-full safeguard

| `logs.db` size | Action |
|---|---|
| > 1 GB | INFO alert (normal operation) |
| > 3 GB | WARN, accelerate retention trim |
| > 5 GB | CRITICAL + emergency tier-down (force archive 90-365d data immediately) |
| > 15 GB | ABSOLUTE CRITICAL + crisis-module triggered |

### Layer 4: CRITICAL bypass + audit immunity

**NEVER rate-limited**:
- CRITICAL severity events
- `audit` table writes
- Compliance trumps rate limiting

Implementation: rate limiter zit in `logging-module` zelf als wrapper rond elke `log()` call. Niet in strategy modules (clean separation).

---

## 10. Schema versioning (Alembic)

### Folder structuur

```
desk/code/migrations/
├── platform/
│   ├── 001_initial_schema.py
│   ├── 002_add_account_dd_budget_field.py
│   └── alembic.ini
├── credentials/
├── journals/
├── logs/
├── analytics/
└── cache/
```

Per database eigen migration history (verschillende lifecycles).

### Workflow

```
1. Wijzig SQLAlchemy model in code
2. alembic revision --autogenerate -m "description"
3. Review + edit autogenerated script
4. Commit naar git
5. Bij app boot: alembic checks current vs head version
6. Pending migrations? → run sequentially in transactions
7. Failure → rollback transaction, halt app, alert
```

### Pre-migration safety

- **Auto-backup vóór elke migration** (forced — geen optie)
- Migration script kan flag `requires_full_app_halt: True` voor major changes
- Failure → rollback transaction, restore from backup if needed, alert
- Alle migrations gelogd in audit

### Rollback policy

- `alembic downgrade` bestaat technisch
- **NEVER auto-rollback** in productie
- Manual only, na backup verification
- Reden: rollback op trade history kan data destroyen — moet bewust gebeuren

---

## 11. Performance monitoring

### A) Slow query logging

SQLAlchemy event hook → log queries > 100ms naar `logs.db`. Stored: source_module, query_hash (SHA256), duration_ms, timestamp. Periodic review via `claude-cli-admin` audit.

### B) DB file size growth

Daily snapshot of all `.db` + `.wal` file sizes:
- Day-over-day: WARN > +50%, CRITICAL > +200%
- Week-over-week: WARN > +100%, CRITICAL > +300%
- Surfaced in home dashboard "system health" sectie

### C) WAL file size monitoring

- WARN als WAL > 100MB (suggesteert checkpoint failure)
- CRITICAL als WAL > 500MB (system probleem)

### D) Lock contention frequency

SQLAlchemy connection pool stats + busy_timeout retry tracking:
- WARN als > 1% van writes hits busy_timeout
- CRITICAL als > 5%

---

## 12. Test data seeding

### Approach: SQLAlchemy fixtures

```
desk/code/seeds/
├── factories.py    # factory_boy classes per model
├── dev.py          # 3 accounts, 5 strats, 100 trades
├── test.py         # minimal voor unit tests
└── demo.py         # realistic production-like (screenshots/demos)
```

### CLI commands

```
desk-cli seed --mode dev       # drop & re-seed full sample
desk-cli seed --mode test      # minimal for unit tests
desk-cli reset                 # drop all tables, recreate from migrations
```

### Safety

- NEVER auto-runs op production
- CLI vereist dual-confirm (`type SEED to confirm`) als `platform.db` non-empty rows heeft

---

## 13. Data export

### Formats supported

- **CSV**: trade history, equity curves, journal exports (tax/external use)
- **JSON**: config exports (account setups, strategy assignments — voor backup naar git)
- **Parquet**: analytics exports voor pandas/notebook research (post-MVP)

### Export triggers

| Trigger | Format | Use case |
|---|---|---|
| UI button "Export trades" | CSV | Tax reporting, external analysis |
| UI button "Export config" | JSON | Backup, migration, git versioning |
| `desk-cli export trades --since 2026-01-01` | CSV | Scriptable bulk exports |
| `desk-cli export analytics --strategy 1003` | Parquet | Notebook research |
| Auto: weekly Sunday | JSON config snapshot | Config drift tracking — `desk/state/config_snapshots/` |

### NL Tax export (post-MVP)

Voor Box 3 / Box 1 reporting per kalenderjaar:
- Alle gerealiseerde P&L per account
- Total fees paid
- Currency conversion (USD account → EUR)
- Format: CSV compatibel met Belastingdienst-templates

Schema ondersteunt dit al (currency apart van pnl, fees apart). Implementatie kan later.

---

## 14. Open items / future considerations

- Cloud sync for backups (external; the files are plain SQLite, so any sync you trust works)
- Migration naar PostgreSQL als schaal eisen veranderen (SQLAlchemy ORM maakt dit een config-line wijziging)
- Streaming exports voor zeer grote queries (memoria-efficient)
- Per-table compression voor archived events

## Changelog

- **2026-05-04**: Initial complete spec na 11-topic discussion. Alle 6 databases gedefinieerd, operational concerns vastgelegd.
