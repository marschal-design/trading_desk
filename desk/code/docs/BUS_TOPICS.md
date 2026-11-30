# Bus Topics — naming convention and canonical list

**Purpose**: every topic the platform publishes or subscribes to, the payload it carries,
and the command/reply contract every command follows.
**Related docs**: `ARCHITECTURE.md` (which module publishes what, and why),
`PLATFORM_PRIMITIVES.md` (what strategies can call), `DATABASE.md` (where the events land).

---

## Naming convention

- Lowercase, dot-namespaced (`<area>.<event>.<id>`)
- Maximaal 3 dot-segments (vermijd diepe nesting). Uitzondering: `<instance_id>`
  mag zelf dots bevatten, dus gesubscribeerde patterns gebruiken daar `**`.
- Last segment = **ID voor filtering** (instance_id, instrument, account_id, etc.)
  zodat subscribers per ID kunnen filteren zonder payload te decoden.
- Wildcards: `*` = precies één segment, `**` = **nul of meer** segmenten
  (dit is de implementatie in `bus/message.py::topic_matches`; eerdere docs zeiden
  "one or more", dat was fout).

### Commands en replies (canoniek, `bus/rpc.py`)

Elke **command** is een gewone publish met een top-level `correlation_id`. De
handler **moet** antwoorden op `<request_topic>.response`, met hetzelfde
`correlation_id` op de envelope, en één van deze twee payloads:

```json
{"ok": true,  "result": <any>, "correlation_id": "<id>", "applied_at": "<iso>"}
{"ok": false, "error": {"code": "<str>", "message": "<str>", "detail": <any>},
 "correlation_id": "<id>", "applied_at": "<iso>"}
```

Dit geldt voor **alles**: lifecycle commands, config-writes, credentials, crisis,
analytics-queries, news-queries en `winglet.<name>.restart`. Er is geen tweede
conventie meer (de oude `analytics.response.<query>.<corr>`-variant is vervallen).

- **Unroutable**: een command zonder subscriber krijgt direct een
  `no_subscriber`-reply van de bus (geen timeout meer).
- **Idempotency**: een command met een `idempotency_key` wordt per sender
  gededupliceerd. Een retry binnen 5 minuten krijgt de gecachte reply en voert de
  handler **niet** opnieuw uit; een tweede poging terwijl de eerste nog loopt
  krijgt `duplicate_in_flight`.
- **Offline**: publiceren op een gesloten socket faalt (`BusNotConnected` /
  `{ok:false}`), het verdwijnt niet stil.

---

## Canonical topic list

### Strategy lifecycle — runtime events (Phase 4)

| Topic | Publisher | Subscribers | Payload |
|---|---|---|---|
| `strategy.signal.<strategy_id>.<instance_id>` | strategy (via BusAccountHandle) | paper-trader / broker-bridge, claude-cli-admin | `{ instance_id, strategy_id, ticket_id, instrument, direction, lots, stop_price, target_price, order_type?, limit_price?, stop_trigger_price?, expires_after_bars?, gate_ticket? }` — non-MARKET fields included only for limit/stop signals (sub-7h additive). `gate_ticket` is an HMAC over the exact order, minted by the handle that ran sizing + the gate (see below). **Pending entries are paper-only today**: the demo/live bridge has no limit/stop support in its broker seam and rejects them with `unsupported_order_type` rather than filling them at market. |
| `strategy.close_request.<instance_id>` | strategy (via BusAccountHandle), UI (operator) | paper-trader / broker-bridge | `{ instance_id?, ticket, reason, fraction? }` — `fraction` absent or `1.0` = full close (CloseEvent); `<1.0` = partial close (PartialCloseEvent), position remains open with reduced lots. `instance_id` is optional: the topic suffix wins. → reply `{ticket, instance_id, instrument, queued, fraction, reason}`; unknown instance/ticket = `not_found` with the open tickets in `detail`. |
| `strategy.modify_request.<instance_id>` | strategy (via BusAccountHandle), UI (operator) | paper-trader / broker-bridge | `{ instance_id?, ticket, reason, stop_price?, target_price?, partial_tp_price?, breakeven? }` — one of the prices or `breakeven: true` is required. `breakeven` lets the ENGINE set the stop to the entry price (it only ever reduces risk; widening is rejected `bad_request`), so the UI never invents a price. → reply `{ticket, queued, stop_price, target_price, reason}`. |
| `strategy.cancel_order_request.<instance_id>` | strategy (via BusAccountHandle.cancel_order, sub-7h) | paper-trader / broker-bridge | `{ instance_id, ticket, reason }` — cancel a pending limit/stop order before fill |
| `strategy.modify_order_request.<instance_id>` | strategy (via BusAccountHandle.modify_order, sub-7h) | paper-trader / broker-bridge | `{ instance_id, ticket, reason, limit_price?, stop_trigger_price?, stop_price?, target_price?, expires_after_bars? }` — modify a pending limit/stop order's parameters before fill |
| `strategy.trade_opened.<instance_id>` | paper-trader / broker-bridge | orchestrator (→ strategy.on_position_update), analytics, UI | `FillEvent` payload — `{ instance_id, ticket_id, trade_id, fill_price, fill_time, stop_price, target_price, risk_at_entry_usd, target_at_entry_usd, rr_at_entry, commission_usd, slippage_pips }` |
| `strategy.trade_closed.<instance_id>` | paper-trader / broker-bridge | orchestrator (→ strategy.on_position_update), analytics, UI | `CloseEvent` payload — `{ instance_id, ticket_id, trade_id, exit_price, exit_time, exit_reason, r_multiple, pnl_usd }` |
| `strategy.trade_partial_closed.<instance_id>` | paper-trader / broker-bridge (Phase 7+) | orchestrator (→ strategy.on_position_update), analytics, UI | `PartialCloseEvent` payload — `{ instance_id, ticket_id, trade_id, fraction_closed, closed_lots, remaining_lots, exit_price, exit_time, reason, partial_pnl_usd, partial_r_multiple }`. Position REMAINS open; Trade row stays `status="open"`; new Leg row with `leg_type="partial_close"` added. |
| `strategy.trade_modified.<instance_id>` | paper-trader / broker-bridge (Phase 7+) | orchestrator (→ strategy.on_position_update), analytics, UI | `ModifyAckEvent` payload — `{ instance_id, ticket_id, trade_id, new_stop_price, new_target_price, modified_at, reason }`. `None` fields = unchanged. Trade row's `stop_price`/`target_price` updated. New Leg row with `leg_type="modify"`. OPEN positions only. |
| `strategy.order_modified.<instance_id>` | paper-trader / broker-bridge (sub-7h) | orchestrator (→ strategy.on_position_update), analytics, UI | `OrderModifyAckEvent` payload — `{ instance_id, ticket_id, instrument, new_limit_price, new_stop_trigger_price, new_stop_price, new_target_price, new_expires_after_bars, modified_at, reason }`. `None` fields = unchanged. PENDING (limit/stop) orders only. |
| `strategy.trade_rejected.<instance_id>` | paper-trader / broker-bridge | orchestrator (→ strategy.on_position_update) | `RejectedSignal` payload — `{ ticket_id, instrument, reason, detail }`. Reasons: spread_too_wide \| news_restricted \| dd_breach \| crisis_locked \| gate_failed \| quote_stale \| insufficient_margin \| invalid_fraction \| modify_no_change \| unknown_ticket \| publish_failed \| order_expired \| cancelled_by_strategy \| news_cancelled \| invalid_modify |
| `strategy.state.<instance_id>` | orchestrator | UI | strategy `get_state()` dict |
| `strategy.heartbeat.<instance_id>` | orchestrator | logging-module, UI | health JSON (per doctrine §4) |
| `config.update.<instance_id>` | UI / CLI | orchestrator | bucket-B diff |

### Gate tickets on open signals (audit C3)

Sizing and the compliance gate (DD / news / weekend / crisis) run inside the strategy's
`BusAccountHandle`. Without proof, the executor could only trust the payload — any local
process that knows the topic could order 500 lots and it would reach the broker. So an
open signal carries `gate_ticket`:

```
v1.<base64url(canonical JSON)>.<base64url(HMAC-SHA256)>
```

The body binds `account_id, instance_id, strategy_id, magic, instrument, direction, lots,
stop_price, target_price, ticket_id, issued_at, expires_at`. The secret is generated once
per brain boot (`DESK_GATE_SECRET` reaches each execution subprocess; paper runs
in-process) and is handed to the handle through `SpawnConfig.gate_secret`.

`paper-trader` and `broker-bridge` verify it when a secret is configured and reject with
`strategy.trade_rejected` `reason ∈ {gate_ticket_missing, gate_ticket_malformed,
gate_ticket_invalid, gate_ticket_expired, gate_ticket_mismatch}` — never touching the
broker. The ticket also means a replayed or escalated payload (`lots`/`stop`/`direction`
changed after signing) is refused. Tickets are for **opens** only: closing and reducing
risk never needs one.

### Strategy lifecycle — commands (Phase 6c.2)

UI + paper-lifecycle-manager publish these; OrchestratorWinglet consumes.

| Topic | Publisher | Subscribers | Payload |
|---|---|---|---|
| `strategy.spawn_request` | UI, paper-lifecycle-manager | orchestrator | `{ strategy_id, account_id, run_tag, auto_start?, overrides?, allow_existing? }` → reply `strategy.spawn_request.response` |
| `strategy.spawn_completed.<instance_id>` | orchestrator | UI, paper-lifecycle-manager | `{ strategy_id, instance_id, auto_started, account_type, magic, correlation_id? }` |
| `strategy.spawn_failed.<correlation_id>` | orchestrator | UI, paper-lifecycle-manager | `{ reason, strategy_id?, correlation_id? }` |
| `strategy.start_request.<instance_id>` | UI | orchestrator | `{}` → reply `{applied, reason?}`. Start een gestopte/gepauzeerde instance opnieuw in-place (zelfde folder, magic en `state.json`, via het `allow_existing`-pad); `applied: false` + `reason: already_running` als hij al loopt; `not_found` als de instance nergens bestaat. |
| `strategy.stop_request.<instance_id>` | UI | orchestrator | `{}` → reply `{applied, reason?}`; `applied: false` + `reason: not_running` als er niets draait (idempotente no-op, geen fout) |
| `strategy.pause_request.<instance_id>` | UI, paper-lifecycle-manager (future) | orchestrator | `{}` → reply `{instance_id, action: "pause", applied, reason?}` (pause = stop + `state.json` kept; resume restarts the same instance). |
| `strategy.resume_request.<instance_id>` | UI, paper-lifecycle-manager (future) | orchestrator | `{}` → reply `{instance_id, action: "resume", applied, reason?}` (resume = start the registered instance in place). |
| `strategy.despawn_request.<instance_id>` | UI | orchestrator | `{}` → reply `{instance_id, action: "despawn", was_running, removed}`. Stops the instance, then deletes its folder + `platform.db` rows (idempotent: a second call answers `removed: false`). Audit line `STRATEGY_DESPAWN` (severity `warning`). Needs a brain started with `SpawnConfig`. |
| `strategy.rescan_templates` | UI | orchestrator | `{}` → reply `{root, root_display, loaded: [strategy_id…], added: [...], removed: [...], problems: [{folder, reason}…]}`. `root` is the absolute path (logs, copy/paste), `root_display` the same path relative to the checkout (`desk/strategies`) so the cockpit never shows a user name. Herleest de import-map (`SpawnConfig.templates_root`, anders de gedeelde parent van `template_dirs`, anders `desk/strategies`), herregistreert wat laadt en swapt de spawn-catalogus **in place** — een nieuwe template is dus spawnbaar zonder brain-restart. Audit line `STRATEGY_TEMPLATES_RESCANNED`. `enabled` van een bestaande strategy blijft staan. |

Elk van deze topics heeft een `<topic>.response` met de canonieke `{ok, result|error}`
payload. De `*_completed` / `*_failed` events blijven bestaan voor observers (UI-refresh),
maar zijn **niet** het antwoord op het command.

**Replies zijn geen commando's.** `BaseWinglet._handle_message` dropt elk topic dat op
`.response` eindigt. Zonder die guard zou een winglet die `strategy.close_request.**`
subscribet zijn eigen antwoord als nieuw commando behandelen en eindeloos antwoorden.

### Data layer

| Topic | Publisher | Subscribers | Payload |
|---|---|---|---|
| `candles.<instrument>.<tf>` | candle-importer | strategy orchestrator, paper-trader, quote-importer, UI | candle dict |
| `quote.<instrument>` | quote-importer (Phase 7+ sub-7d) | paper-trader (cache latest for spread re-check), orchestrator (fan out to BusAccountHandle caches), UI | `{instrument, bid, ask, spread, spread_pips, timestamp (iso), source}` — source = "synth" on paper, "mt5_<account_id>" on demo/live (live path deferred to Phase 8). One quote per candle close on paper. |
| `news.event.<instrument>` | news-importer | strategy orchestrator, prop/demo-manager, UI | event dict |
| `news.event_imminent.<event_id>` | news-importer (Phase 7+ P1) | paper-trader (force-close + cancel pending on affected accounts), orchestrator (dispatch NewsEvent to on_news_event), UI | `{event_id, event_name, impact, currencies: list[str], scheduled_at (iso), restriction_window_start (iso), restriction_window_end (iso), is_restricted}` — fired ONCE per event when restriction window opens (T-70min for FTMO-strict). Idempotent: dispatched_event_ids tracked in news-importer. |
| `news.refreshed` | news-importer | UI | `{n_new, n_updated, ts_utc}` |
| `news.refresh_now` + `.response` | UI / CLI | news-importer | force a poll |
| `news.is_restricted` + `.response` | strategy orchestrator | news-importer | `{instrument, ts_utc}` → restriction check |
| `news.request.events` | UI (Phase 6c.3) | news-importer | `{start_iso, end_iso, restricted_only?, instrument_filter?}` → reply op `news.request.events.response` || `news.health_critical` | news-importer | notification-module | `{reason, consecutive_failures}` |
| `account.state.<account_id>` | account-state-provider (Phase 4), paper-trader | prop/demo-manager, UI | snapshot. Paper includes `open_positions[]` with per-position detail the cockpit acts on: `{instance_id, account_id, ticket, trade_id, instrument, direction, lots, entry_price, current_price, stop_price, target_price, unrealized_pnl_usd, current_r, pct_to_sl, pct_to_tp}`. The compliance gate ignores the array; the UI cannot command a position it cannot see. |
| `terminal.status.<account_id>` | terminal-manager | UI | terminal health |

### Safety + crisis (Phase 2)

| Topic | Publisher | Subscribers |
|---|---|---|
| `crisis.trigger` | crisis-module **command** (UI, Telegram) | crisis-module | `{mode, reason, confirmed:true}` → reply `crisis.trigger.response` |
| `crisis.clear` | crisis-module **command** (UI, Telegram) | crisis-module | `{confirm_token:"RESUME"}` → reply `crisis.clear.response` |
| `crisis.activated` | crisis-module | orchestrator, terminal-manager, UI | `{mode, reason, lockfile_written}` |
| `crisis.<mode>` (kill_all/kick_credentials/nuclear) | crisis-module (**event**, niet een command) | strategy orchestrator, terminal-manager, credential-manager, paper-trader, broker-bridge, prop/demo gate, UI | `{mode, reason}` |
| `crisis.cleared` | crisis-module (via `crisis.clear`) | prop/demo gate, broker-bridge (re-arms its instances), UI | `{prior_metadata}` |
| `notify.send` | any module | notification-module | |
| `notify.send.telegram` | notification-module (Phase 6c.1) | telegram-bot | |
| `notify.send.ui_toast` | notification-module (Phase 6c.1) | UI | |
| `logs.audit` | any module | logging-module | |

> **Eén crisis-pad**: `crisis.trigger` is de enige manier om een crisis te starten.
> De crisis-module schrijft de lockfile (per mode), publiceert `crisis.activated`
> én — wanneer de mode posities sluit — het `crisis.kill_all`-event waar de
> execution-winglets naar luisteren. `crisis.clear` is de enige manier om te
> herstellen. UI en Telegram sturen nooit meer `crisis.kill_all`/`crisis.cleared`
> als commando.

### Admin + analytics queries (Phase 5 + 6c.2)

| Topic | Publisher | Subscribers | Payload |
|---|---|---|---|
| `claude.consult.<pattern>.<correlation_id>` | strategy orchestrator | claude-cli-admin | consult request |
| `claude_admin.chat.<correlation_id>` | telegram-bot (via `/ask`), UI | claude-cli-admin | `{ user_message, source? }` |
| `claude_admin.chat.response.<correlation_id>` | claude-cli-admin | telegram-bot, UI | `{ reply, ok }` |
| `analytics.metric.<period>` | analytics-module | UI | metric dict |
| `analytics.request.<query>` | UI | analytics-module | query params (account_id etc.) → reply `analytics.request.<query>.response` met `{ok, result}` || `analytics.approved_strategies.changed` | UI / promotion flow (future) | paper-lifecycle-manager | `{}` — registry mutation event |

Supported `<query>` values: `equity_curve`, `daily_pnl`, `instance_performance`, `strategies_list`, `accounts_list`, `instances_list`, `trades_for_account` (Phase 6c.4 — payload `{account_id, limit?, offset?}` → recent trades newest-first, paginated), `strategy_stats` (Phase 6e.1 — payload `{strategy_id?, account_type?='paper', include_open?=False}` → per-strategy R-multiple aggregates incl. trade_count, win_rate, cum_r, normalized_pnl_usd via R-anchor $1000), `strategies_problems`.

`analytics.request.strategies_problems` (fase 4/S3) antwoordt met `{root, loaded: [strategy_id…], problems: [{folder, path, strategy_id, reason, detail}…]}`. Het scant de strategies-map **op het moment van de query** (geen boot-snapshot), zodat een gerepareerde `default_config.json` na een refresh verdwijnt. `reason` is één regel die het veld bij naam noemt; `detail` is de ruwe fout voor een bugrapport. De Strategy Manager toont dit als waarschuwing boven de lijst.

### Winglet lifecycle (Phase 6a)

| Topic | Publisher | Subscribers | Payload |
|---|---|---|---|
| `winglet.<name>.online` | every winglet (on `start()`) | UI, logging-module | `{ pid?, version? }` |
| `winglet.<name>.offline` | every winglet (on `stop()`) | UI, logging-module | `{}` |
| `winglet.<name>.heartbeat` | every winglet (periodic) | UI, logging-module | `{ state }` |
| `winglet.<name>.restart` | UI (Management tab) | elke winglet (**command**) | `{ source }` → reply `winglet.<name>.restart.response`; `restart_not_supported` als de winglet geen veilige in-process restart heeft (default) |
| `logs.event` | logging-module forwarder | UI | log line |
| `logs.metrics` | logging-module | UI | aggregate dict |

---

## Routing semantics

- **Eén request/response-regel** (zie "Commands en replies"): request
  `<topic>` → reply `<topic>.response`, `correlation_id` top-level, payload
  `{ok, result|error}`. De UI gebruikt `busCall()`; Python gebruikt
  `BusClient.call()`.
- **Geen request/response RPC voor gate-checks**: subscribers cachen state uit
  broadcast-topics (bv. prop/demo-manager cachet `account.state.<account_id>`).
  RPC is alleen voor commands en queries.
- **Unroutable**: de server antwoordt direct met `no_subscriber` op een command
  zonder subscriber. Een event zonder subscriber wordt stil gedropt (dat is ok).
- **Idempotency**: commands kunnen een `idempotency_key` meesturen; de bus
  dedupliceert retries per sender (TTL 5 min) en antwoordt met de gecachte reply.
- **Offline publiceren faalt**: `BusClient.publish()` gooit `BusNotConnected`,
  `BusBridge.publish()` geeft `{ok:false, error:{code:"not_connected"}}`. De UI
  toont dat als fout i.p.v. als succes.
- **Reconnect**: de Python-client en de Electron-bridge reconnecten met backoff,
  her-subscriben al hun patterns, en de bridge heeft een ping/pong-watchdog voor
  half-open sockets.
- **Wildcards**: `*` matcht één segment; `**` matcht nul of meer segmenten.
  Gebruik `**` voor instance-id-suffixed topics (instance_ids hebben dots).
- **Fan-out**: de server begrenst frames op 1 MiB en geeft elke `send` een
  timeout, zodat één trage consumer de rest niet ophoudt.

---

## Crisis flow into strategies

Per Phase 4 design decision: orchestrator subscribes to `crisis.<mode>`, then calls `strategy.on_crisis(mode)` for each owned instance. Strategies do not subscribe directly.

---

## Phase 10 — Account Protection & Risk Discipline (added 2026-06-04)

| Topic | Direction | Publisher → Subscriber | Payload |
|---|---|---|---|
| `account.state.<id>` | (existing) persisted | publishers → **`AccountStateWriter`** (brain, 10.E) | snapshot → `analytics.account_state_snapshots` (throttled ≥60s + always on-event) |
| `config.set_instance_risk.<instance_id>` | request | UI → OrchestratorWinglet (10.G) | `{risk_per_trade_pct}` → persist override + in-place reload; reply `{instance_id, risk_per_trade_pct, was_running}` |
| `config.set_account.<account_id>` | request | UI → OrchestratorWinglet (10.G) | `{initial_balance_usd?, daily_dd_budget_pct?}` → platform.db; reply `{account_id, updated}` |
| `account.config.updated.<account_id>` | event | OrchestratorWinglet → PropDemoManagerWinglet | `{account_id, initial_balance_usd?, daily_dd_budget_pct?}` → live anchor-map update |
| `notify.send` | alert | risk governor / open-risk gate / config-reload → NotificationModule + UI AlertFeed | `{severity, title, body, source}` — sizing rejects, open-risk blocks, gate-can't-assess, instance-went-dark |

Analytics request/response queries added in Phase 10 (`analytics.request.<q>.<corr>` → `analytics.response.<q>.<corr>`): `account_health`, `open_risk`, `compliance_caps`.

---

### Credentials (credential-manager)

| Topic | Direction | Payload → reply |
|---|---|---|
| `cred.list` | UI → credential-manager | `{}` → `{key_names: [str]}` |
| `cred.has_active` | UI / modules → credential-manager | `{key_name}` → `{key_name, present}` |
| `cred.get` | modules → credential-manager | `{key_name}` → `{key_name, plaintext_b64}` (DENIED bij crisis-lock) |
| `cred.store` | UI → credential-manager | `{key_name, plaintext_b64}` → `{key_name, credential_id}` |
| `cred.revoke` | UI → credential-manager | `{key_name}` → `{key_name, revoked_count}` |

Alle replies volgen de canonieke `{ok, result|error}`-vorm op `<topic>.response`.

---

## Open / future

- Bus topic versioning (e.g. `strategy.signal.v2.*`) if payload schema breaks compat — defer until first breaking change.
- Multi-broker disambiguation in `account.state.*`: account_id is already broker-scoped (`ic_demo_1`, `ftmo_live_1`), so no `broker.` prefix needed.
