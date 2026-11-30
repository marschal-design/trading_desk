# Operations

How to run Desk day to day: start it in the background, check it is healthy, stop it,
back it up, and get out of trouble. Everything here assumes Windows and a repository at
the current directory; the CLI is `desk.cmd` (or `.\desk.ps1` if you are already in
PowerShell — see the note in [README](../README.md#run-it-in-the-background)).

## Start, inspect, stop

```powershell
.\desk.cmd start --brain operator --ui   # brain detached, then the cockpit
.\desk.cmd status                        # what runs, and is it still answering
.\desk.cmd doctor                        # runtime, schema versions, every DB root
.\desk.cmd logs -f                       # follow the brain log
.\desk.cmd stop                          # graceful shutdown, terminate only if it hangs
```

`--brain` defaults to **`desk_run`**, the paper-only pilot. Pass `--brain operator` for the
brain that also executes demo/live orders — that is the one you want with a broker account
configured.

Normal operation does not need an open terminal. The brain is spawned without a console
window and writes to `desk/state/logs/brain.log`; the cockpit is detached, so no stray
`cmd` window sits behind it and closing the shell cannot take the platform down.

`state/runtime.json` records the pid, boot time, bus url and log path. `status` combines
that file with a live `system.status` answer, and treats neither as sufficient alone: a
listening port with the wrong pid, or a recorded pid that is gone, is reported as such.

**Ready means ready.** `system.status` answers while winglets are still starting, so the
reply carries `boot_complete`. `start` waits for it and `status` shows `BOOTING` until it
is true — that is why a freshly started platform does not greet you with `no_subscriber`
for a module that has not subscribed yet. The cockpit's "restart bus" waits for the same
signal.

**Closing the cockpit does not stop the brain.** Shutting a window must not silently stop
a trading process; use `desk stop`.

**Stop is graceful first.** `stop` sends `system.shutdown`, the brain stops winglets in
reverse order, closes the bus and disposes its engines (the same path as Ctrl-C). Only a
brain that ignores the request for `--timeout` seconds (default 20) is terminated by pid.
The recorded pid is the one the brain reports about itself, because a venv `python.exe` is
a launcher that re-executes the real interpreter as a child.

## Health check

When the operator brain is healthy:

- the bus answers on `ws://127.0.0.1:7777`, and the log ends with the streaming line for
  the brain that is running;
- `status` prints the pid, the boot time and READY;
- the cockpit's Home tab shows green LEDs for the winglets that are *started in this
  brain*, demo/paper account cards with equity and drawdown, and a filling calendar.

A grey LED means that module is not running in this brain — often expected for the
optional ones (`telegram-bot`, `claude-cli-admin`, `admin-watchdog`). A grey LED for
`strategy-orchestrator` or `paper-trader` would be a bug.

Two log lines are benign and can be ignored: `Unknown restriction token '<symbol>'` (the
news checker matching an event for an instrument you do not trade) and the aborted
handshake noise that busy localhost probes cause.

## Backups

```powershell
cd desk\code
.venv\Scripts\python.exe -m scripts.backup_dbs            # keep the newest 14
.venv\Scripts\python.exe -m scripts.backup_dbs --keep 30
```

Each `*.db` is snapshotted with `VACUUM INTO`, which produces a consistent file even while
the brain is writing (safer than a copy; no WAL checkpoint needed). The shared
`credentials.db` and the instance `state.json` tree are included. Output goes to
`desk/state/backups/backup_<UTCstamp>/`.

**Restore:** stop the brain, copy the chosen `backup_<stamp>/*.db` back into the DB root
(`desk/state/operator_dbs/` for the operator brain, `desk/code/desk-data/` for
`desk_run`), put `credentials.db` back into `desk/state/dbs/`, restore the `instances/` folder
next to the DBs, and
start again. Schema migrations run forward on boot, so an older backup is upgraded rather
than refused.

## Schema changes

`make_prod_engines` runs `create_all` and then the migration steps after it on every boot.
`create_all` adds missing tables; the migration steps add missing columns and, when a type
changes, rebuild the table (FKs off, `PRAGMA foreign_key_check` before commit, rollback on
violation). Adding a field to a model therefore needs no manual `ALTER TABLE` — but it does
need a migration step, because a *type* change is not something `create_all` can do. See
[DATABASE.md](../desk/code/docs/DATABASE.md).

## Emergency stop

- **Kill switch.** The cockpit's KillSwitch publishes `crisis.trigger`, which writes the
  crisis lockfile and then emits `crisis.kill_all`; the gate blocks new entries and the
  crisis path flattens positions. Resume publishes `crisis.clear` (token `RESUME`) — that
  command, not an event, is the only way back.
- **Hard kill.** Stop the brain and the execution processes, and close the terminals. Open
  positions keep their server-side SL/TP at the broker; nothing about stopping Desk closes
  them.

Never kill "all python" on a machine that runs other trading software — stop the specific
pids `status` reports.

## Adding an account

1. Create and log in to the terminal with the broker (the wizard's slots, or your own
   install), verify the connection, and enable AutoTrading.
2. Register the credentials in **Management → Credentials** (or
   `python scripts/setup_credentials.py`).
3. Add the account row so the platform knows about it (the cockpit's account screens, or
   the ORM directly — there is no dedicated CLI for this yet).
4. Run `python -m scripts.discover_symbols --account <account_id>` once, so broker-specific
   symbol names are recorded.

## Gotchas worth knowing

- **AutoTrading off means silent rejection.** `place_order` succeeds, MT5 rejects the
  order, and nothing appears in `journals.db`. Run `enable_autotrading` for the account
  before expecting fills.
- **Never start a second brain on a live port.** Two brains double-bind the bus and corrupt
  state. The launchers are idempotent and reuse a bus that is already up.
- **An idle paper account appears on the next bar**, because `paper-trader` publishes
  account state per bar rather than polling. Not a fault.
- **MT5 quirks that bite strategies:** the order comment is capped at 24 characters, a
  symbol must be selected before it ticks, realized PnL comes from
  `history_deals_get(position=id)`, and `mt5.initialize()` may run once per process — which
  is exactly why each demo/live account gets its own execution process.
- **Use `powershell`, not `pwsh`**, on a stock install: PowerShell 7 is not there. And
  never `Start-Process npm` — that resolves `npm.ps1` and opens it in Notepad.

## Machine maintenance

**By default Desk changes nothing about your machine.** The watchdog installer is inert
without switches: it prints what the options would do.

```powershell
powershell -ExecutionPolicy Bypass -File desk/code/scripts/install_watchdog.ps1
powershell -ExecutionPolicy Bypass -File desk/code/scripts/install_watchdog.ps1 -EnableMaintenanceReboot
.\desk.ps1 preflight-reboot          # exit 0 = safe to reboot, exit 3 = do not
```

The scheduled task never reboots on its own: it runs `desk_reboot.ps1`, which requires
enough uptime, then asks the platform's own databases (`preflight-reboot`: open trades,
resting pending orders, the crisis lock — unreadable means block), then stops the brain
gracefully, then reboots without `/f`. Every decision, including refusals, is appended to
`desk/state/logs/reboot.log`. `-DryRun` shows the decision without rebooting.

Auto-logon still exists but requires an explicit acknowledgement, because Windows stores
that password in the registry in plaintext. No script touches the bootloader.
