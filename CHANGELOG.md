# Changelog

All notable changes to Desk are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning: [Semantic Versioning](https://semver.org/); the project is pre-1.0.

## [Unreleased]

## [0.1.1] — 2026-12-04

### Security

- Cleared every Dependabot advisory that had a patched release: `certifi` (critical),
  `cross-spawn` and `tinypool` (critical), `ws`, `source-map-js`, `tar`, `glob`,
  `minimatch`, `opentelemetry-api` and `pytest` (medium). The cockpit toolchain moved to
  Electron 45, Vite 8, Vitest 5, React Router 7 and TypeScript 5.9; the node floor is
  now `>=22.12.0` because Vitest 5 requires it.
- Three advisories stay open inside `electron-builder@26.18.0`'s own pins (`tar`,
  `minimatch`, `@electron/universal`). There is no released version that carries the
  fixes, forcing the majors would break the installer build, and the package is a
  devDependency that never reaches a user's machine. Documented in PUBLISHING.md;
  Dependabot will flag the moment electron-builder 27 ships.

### Added

- **Canonical bus command/reply contract** (`bus/rpc.py`): every command replies on
  `<topic>.response` with `{ok, result|error}`, a top-level `correlation_id`, and an
  `applied_at` timestamp. Replaces the two ad-hoc RPC conventions.
- `BusClient.call()` and `CommandResult`/`CommandError` with typed error codes.
- **Bus reliability**: reconnect with exponential backoff + resubscribe (Python),
  ping/pong watchdog (Electron bridge), 1 MiB frame cap, per-send timeout, and a
  fast `no_subscriber` reply instead of a timeout.
- **Operator action surface** (cockpit): Start / Pause / Resume / Stop / Remove per
  instance, and Close / Partial close / Break-even / manual SL-TP per open position.
  Every action resolves to one toast carrying the bus reply's own message, and buttons
  disable while in flight.
- `BaseWinglet.run_command()` + `CommandRejected`: a handler can no longer end
  silently — it returns a result or a specific error code.
- `strategy.despawn_request.<instance_id>`: stop + delete the instance folder and
  `platform.db` rows, with an audit line.
- `breakeven: true` on `strategy.modify_request`: the engine derives the stop from
  the entry price (and refuses to widen a stop), so the UI never sends a price.
- `account.state.*` now carries per-position detail (including `instance_id`) on
  paper, which is what makes the cockpit's position table actionable.
- `lib/topics.ts`: one `KNOWN_MODULES` list and one set of topic builders for the
  whole renderer (Home and Management previously kept duplicate module lists).
- **Background runtime**: `desk.ps1 start|stop|status|logs` (backed by
  `runtime/supervisor.py`) starts the brain and the cockpit with no console window,
  records them in `state/runtime.json`, and stops them through the bus
  (`system.shutdown`) before ever terminating a pid.
- `modules/runtime_control`: the brain answers `system.status` (pid, boot time,
  DB root, live winglet states) and accepts `system.shutdown` for a normal shutdown.
- **Reboot preflight** (`runtime/preflight.py` + `desk.ps1 preflight-reboot`): a local,
  conservative verdict — open trades, resting limit/stop orders and an active crisis
  lock block a reboot; an unreadable DB blocks too.
- **Versioned schemas** (`db/migrations.py`): every DB file carries a `schema_version`
  and a `schema_migrations` history. Boot = additive repair → pending steps → stamp; a
  failing step leaves the file at its old version.
- **`desk.ps1 doctor`**: runtime state, schema versions and every database root on
  disk, including a warning when the root in use is empty while another one has data.
- **Strategy diagnostics**: `analytics.request.strategies_problems` reports every
  template folder that failed to load, with a one-line reason (`default_config.json
  schema invalid: 1 errors: regime_filter — Extra inputs are not permitted`). The
  Strategy Manager shows it as a warning; `scripts/first_run.py` prints the same list.
- **Idempotent commands**: an `idempotency_key` makes retries return the cached reply
  without re-executing; a duplicate in flight answers `duplicate_in_flight`.
- Command acknowledgements + audit lines for lifecycle, config, spawn, crisis,
  credentials, news and analytics actions.
- `winglet.<name>.restart` now has a real handler (`restart_not_supported` by default,
  opt-in `on_restart()`).
- **First-run**: `modules/strategy_harness/bundled.py` discovers/registers the bundled
  templates; `desk_run` and `operator` do it at boot; a `paper_1` account is seeded;
  `scripts/first_run.py` does the same from the CLI.
- **Setup wizard hardening**: `desk/state/logs/setup.log` + "Copy diagnostics",
  install-state detection, preflight checks (permissions, disk, source-in-target,
  running terminals, network shares), per-terminal clone progress with Cancel,
  skip `npm ci` when the lockfile matches, retry once on Windows file locks, and an
  unattended AutoTrading runner with per-account status.
- Shared DB-root helpers (`db/engines.py`: `run_db_root`, `operator_db_root`).
- Root project files: README, SECURITY, CONTRIBUTING, CLA, CODE_OF_CONDUCT, this
  changelog, editorconfig, gitattributes, env example, issue/PR templates, dependabot.
- **License settled**: PolyForm Perimeter 1.0.1 (`LICENSE`), with `NOTICE` for the
  required notice line and `TRADEMARK.md` for the brand policy. Source-available:
  any use is permitted except providing a competing product.
- **End-to-end tests**: one boots the brain as a real process and stops it over the bus
  (`system.status` → `system.shutdown` → exit 0), one drives the whole cockpit command
  surface on a real bus and the production DB bootstrap. Both run in CI.
- **Cockpit design system** (`documentation/DESIGN_SYSTEM.md`): design tokens for dark
  *and* light, twelve primitives in `src/ui/` (Button, Card, Table, Badge, EmptyState,
  Field/Input/Select/Checkbox, Stat/StatRow, PageHeader, Dialog/ConfirmDialog, Menu,
  Tooltip), and a shell with a grouped sidebar plus a content column that no longer
  runs the full width of a wide monitor.
- **Theme switch** (system / dark / light, persisted, applied before first paint).
- Sidebar footer answers "is this alive?" in one line (bus state, modules online,
  accounts publishing) and the crisis lock is a strip with a **Resume** action instead
  of a red button that looked like every other red thing.
- **Importing a strategy is now a button, not a restart**: `strategy.rescan_templates`
  re-reads the templates folder, re-registers what loads, swaps the spawn catalogue in
  place and answers with `added` / `removed` / `problems`. The Strategies page shows the
  exact folder path, a **Rescan folder** button and the rejected folders next to it.
- **Live scorecard in Analytics**: paper, demo *and* live each get their own table, so a
  funded account is no longer invisible. Empty tables now name the next step (how many
  templates are ready → spawn one in Strategies).
- **Readiness is explicit**: `system.status` carries `boot_complete`, set by the entry
  point once its whole composition has subscribed. `desk start` waits for it and
  `desk status` shows `BOOTING` until then, instead of treating the first answer as
  "the brain is up" (which is how a freshly started platform could answer
  `no_subscriber` for a module that was still starting).
- **`template_extras`** in `default_config.json`: a template's own top-level config block
  (e.g. `regime_filter`) is now allowed and copied into the instance config, while a
  typo in a platform key is still a load error.
- **`desk-cli` acts on the real database**: it resolves `--db` · `DESK_DB_ROOT` · the
  running brain's reported root · the root that holds the data, prints which one it
  used, and a read no longer creates an empty `platform.db` in the wrong root.
- **Gate tickets on every open** (`modules/strategy_harness/gate_ticket.py`): a signal
  carries an HMAC over the exact order (account, instance, magic, instrument, side,
  lots, stop, target, ticket, expiry), signed with a secret generated per brain boot.
  The paper engine and the demo/live bridge refuse a signal without a valid ticket that
  matches the payload, so a process that only knows the topic name can no longer order a
  size the platform never approved. `execution_runner` refuses to start without
  `DESK_GATE_SECRET` (explicit `--allow-unverified-signals` for debugging). Closes the
  last part of audit C3.
- **The cockpit waits for real readiness**: `bus:restart` asks the brain for
  `system.status` and requires `boot_complete`, instead of treating an open port as "up".
- **Quieter brain log**: readiness probes (supervisor, `desk status`, the cockpit) open a
  TCP connection and vanish; `websockets` logged every one at ERROR with an `EOFError`
  traceback. Those aborts are filtered; real handshake failures still surface.
- **`desk-cli`** prints which `platform.db` it acted on, and `acceptance_run` checks the
  replay CSVs before booting so a missing feed is a one-line message, not a traceback.
- **Money is stored exactly** (`db/types.py`): every USD column is `INTEGER` micro-units
  in SQLite and a float in Python, so `SUM(pnl_usd)` is exact instead of drifting, without
  touching a single read path (audit L7). The migration rebuilds the affected tables
  (foreign keys off, integrity checked before commit) and is a no-op on a converted file.
- **News dispatch survives a restart** (audit M7/M8): the event id is the
  `economic_events` primary key instead of a hash of minute+title-prefix+instrument (two
  events could collide, and a title edit re-fired one), and the dispatched set is seeded
  from the analytics dispatch trail at boot, so a restart inside the imminent window no
  longer auto-closes the same positions twice. The trail row is written before the
  publish: a failed publish is recorded as handled rather than retried.
- **The public snapshot is self-verifying** (`export_public`): it now runs `ruff format`
  over the export (so the first public commit is the formatted one, without re-formatting
  the private tree), writes a `.public-snapshot` marker the CI format gate keys off, and
  refuses to finish if the snapshot contains a blocked path, a tool cache, a machine
  path (`C:\Users\<name>`, `/home/<name>/`, or any raw drive path in docs and data files),
  or a **relative documentation link or `#anchor` that does not resolve inside the
  snapshot**.
- **Personal export choices moved out of the code**: `.public-excludes` (gitignored) holds
  the prefixes that are yours — private strategy folders, scratch paths — so they never
  become project policy. `--exclude-from` / `--exclude` override it per run.
- **Publishing a release keeps history**: `--commit` rebuilds the tree on top of the
  published repository (`.git` preserved, stale files removed, no commit when nothing
  changed) and `--push` sends it; `--init-git` is now only for the first publication. The
  verifier ignores the snapshot's own `.git`, and a commit falls back to a neutral identity
  when the machine has none configured — a fresh CI runner otherwise cannot even commit.
- `documentation/PUBLISHING.md`: the snapshot workflow, the release checklist and the
  signing posture in one place.

### Documentation

- **Public documentation set** (`docs/`): `README.md` (map), `explanation.md` (how it
  works), `security-model.md` (what is enforced, plus the audit summary), `operations.md`
  (run it, back it up, recover it), `troubleshooting.md`, `strategies.md`, `roadmap.md`
  (what is still missing) and `faq.md`.
- `desk/code/docs/ARCHITECTURE.md` rewritten as a current English architecture page
  (processes, module responsibilities, the order path, the data files); the previous
  chronological decisions log is archived privately.
- `desk/code/docs/PLATFORM_PRIMITIVES.md` and `SHARED_LIBRARY_GUIDE.md` are part of the
  public set; every cross-reference to an internal-only doc was removed so the shipped
  docs have no dangling links.
- **The README names the optional Claude consult path** (off by default, beside the order
  path, never in it) and says that widening AI-assisted decisions is the next direction; the
  roadmap records what turning it into a first-class layer would actually take.
- **Two templates ship as worked examples** (`v2-btc-simpel`, `v17-sol-liquidity-sweep-reversion`):
  their four mandatory docs are now self-contained (no pointers into the private research
  tree, no internal ticket numbers), `research_path` points at their own backtest doc, and
  the v17 skill doc no longer claims to be a pointer to private material. The other research
  ports stay private, as do `research/old_run`, `desk/_archive` and the pre-redesign
  `desk/design` mockups.

### Changed

- Analytics and news queries use the canonical contract:
  `analytics.request.<query>` → `analytics.request.<query>.response`;
  `news.request.events` → `news.request.events.response`.
- Credential replies use `{ok, result}`; the UI reads `result` instead of `status`.
- The cockpit uses one `busCall()` helper; publishing while disconnected now reports
  an error instead of pretending success.
- `desk_run` resolves its DB root independently of the current directory.
- `exe_for()` resolves the terminal path at call time instead of import time.

### Fixed

- **The cockpit leaked the machine's user name**: the strategy-template panel printed the
  absolute folder (`C:\Users\<name>\…`), including in any screenshot of it. The brain now
  sends `root_display` (the same path relative to the checkout, `desk/strategies`) and the
  panel shows that, with the absolute path kept in the tooltip. `db.engines.display_path()`
  is the one place that decides.
- **`run_ui.ps1` refused to start when Node was not on `PATH`**, although the project ships
  a vendored Node. It now falls back to `desk/vendors/node/…` and only fails when neither
  exists.
- **`dev_runner` seeded `ftmo_demo_1` / `ftmo_live_1` accounts**, which reads like a funded
  account in a screenshot. The sample data is now `sample_paper` / `sample_demo` /
  `sample_live` with broker `sample`.
- **Crisis resume did nothing to the lockfile**: the UI published the `crisis.cleared`
  *event* instead of the `crisis.clear` *command*, leaving the lock in place.
- **Kill switch left no lockfile**: the UI published `crisis.kill_all` directly,
  bypassing `crisis.trigger`. There is now one crisis path.
- **Module restart button was a no-op** (no subscriber for `winglet.*.restart`).
- **"(Re)start bus" started `desk_run` regardless of the active brain** and reported
  success before the bus was reachable. It now checks the port, picks `operator` when
  credentials exist, health-gates, and reports the outcome.
- **Subscription leak**: per-query response subscriptions were never unsubscribed.
- **Replies were re-dispatched as commands**: a winglet subscribed to
  `strategy.close_request.**` also received its own `.response` and answered it,
  forever. `BaseWinglet` now drops reply topics.
- **Positions were invisible**: `account.state.*` always published an empty
  `open_positions` array, so the cockpit's position table could never fill.
- **Re-registering templates reset the operator's `enabled` flag**: every boot (and now
  every folder rescan) wrote `enabled=False` over an existing row. Registration keeps
  the stored flag unless the caller sets it explicitly.
- **A rejected strategy template disappeared silently.** The loader skipped it with a
  log line nobody reads, so the cockpit simply showed fewer strategies. It is now
  reported with the offending field, both in the UI and in `first_run`.
- **Stopping meant killing**: there was no way to ask the brain to stop other than
  killing its pid. `system.shutdown` now takes the normal shutdown path.
- **A scheduled reboot could arrive unannounced**: `install_watchdog.ps1` registered a
  weekly `shutdown /r /t 120 /f` as SYSTEM with `-StartWhenAvailable`, so a missed run
  fired right after the next boot, force-closing every application. The reboot is now
  opt-in, uptime-based, refuses when anything is at stake, stops the brain gracefully
  first, and never uses `/f`.
- `install_watchdog.ps1` no longer runs `bcdedit` and no longer stores a password
  without an explicit acknowledgement.
- **`--state-dir` did not isolate the databases**: it moved `runtime.json` and the logs
  but the brain kept opening the old DB root. The supervisor now sets `DESK_DB_ROOT`,
  and the brain reports its real root through `system.status`.
- **21 broken relative links across the docs** (`README.md` pointed at
  `documentation/…` instead of `desk/documentation/…`, and the docs index used paths
  that only worked from a different root). All 149 markdown files now resolve, in the
  repo and in the public snapshot.
- **Offline publish looked successful** in the UI.
- Flaky `test_list_open_newest_first` (same-second ordering) → deterministic id tiebreak.
- A spawn with an unknown account returned a raw FOREIGN KEY traceback; it now returns
  `not_found` with the known account ids.
- **`strategy.start_request` / `resume_request` could never restart anything**: the
  handler only looked at the *running* instance list, so a paused instance always
  answered `not_found ("spawn it first")` and the cockpit's Resume button was a dead
  end. It now respawns the registered instance in place (same folder, magic and
  `state.json`) and reports `applied: true`, or an explicit failure instead of silence.
- **A bundled template with its own `vendor/` folder could not spawn**: the instance
  folder only received `strategy.py` + `signal/` + `execution/`, so a strategy that
  imports its bundled evaluator relative to its own file died at `init()` with
  `No module named 'vendor'`. Instances now get all runtime support (vendor, data,
  caches) and only dev-only entries (tests/, docs/, *.md, module.json) stay behind.
- **An unroutable event could evict a cached idempotent reply**, so a retry executed
  the command a second time. The reply window is now only released by the command it
  belongs to, and `_inflight` is cleared with it.
- A docs link pointed at `../desk/_archive/`, which only exists relative to a different
  root; it now points at the archive folder itself.
- **A running instance showed as `stopped` in the cockpit**: `platform.db.instances.status`
  was written once at spawn and never updated, so the status badge lied, the action
  buttons were gated on the wrong state, and `strategy-grouping` (which queries
  `status == "running"`) never matched anything. Start/stop now persist the status, and
  a fresh boot clears rows left behind by a crash.
- **A bundled template with its own `vendor/` folder could not be started** until the
  spawner copied runtime support into the instance folder (see above).
- The cockpit's destructive actions (close, partial close, remove instance) now ask in a
  real dialog with the ticket/instance spelled out, instead of `window.confirm`.
- **A `pause` request answered `action: "stop"`** (it is mapped to stop internally), which
  reads like a misrouted command in any client that prints the reply. The reply now
  carries the verb the caller asked for.
- **A limit/stop entry on demo/live silently became a MARKET fill**: the bridge ignored
  `order_type`, so a strategy waiting for a better price got filled at the current one —
  a different trade. The broker seam has no pending orders yet, so the bridge now
  rejects those signals with `unsupported_order_type` instead. Paper accounts are
  unaffected (they queue pending orders as designed).

## [0.1.0] — 2026-07-24

Initial V2 platform: bus, winglets, risk/compliance gate, paper + demo execution,
Electron cockpit, setup wizard, research engine skeleton. See
`documentation/HANDOFF.md` for the full history.
