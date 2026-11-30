# Troubleshooting

Every entry here happened for real. Each one names the symptom you see, the cause, and the
command that tells you what is going on.

## `.\desk.ps1` opens Notepad instead of running

**Cause:** a `.ps1` has no file association on a stock Windows install, so double-clicking
(or typing it outside PowerShell) hands the file to the default text editor.
**Fix:** use `.\desk.cmd …` — the wrapper calls PowerShell with `-ExecutionPolicy Bypass
-File` and works from `cmd.exe`, Git Bash and the Run box. Inside PowerShell, `.\desk.ps1`
works too.

## `desk start` says "a brain is already running"

**Cause:** `desk/state/runtime.json` records a live pid. The supervisor refuses to start a
second brain instead of guessing which one you mean.
**Fix:**

```powershell
.\desk.cmd status     # is it really the brain? does it answer?
.\desk.cmd stop       # graceful shutdown
```

If the pid is gone, `status` says the record is stale and `start` proceeds. If a *different*
process reused the pid, `status` compares the OS create-time and says so.

## `no_subscriber` for a module that should exist

**Cause:** the command reached the bus before that winglet subscribed. The bus fails fast by
design rather than hanging.
**Fix:** normally you should not see this — `desk start` waits for `boot_complete` before
handing over. If you see it from a script you wrote, you are talking to a brain that is
still booting: poll `system.status` and wait for `boot_complete: true`.

## The cockpit shows an empty platform, but I have data

**Cause:** the brain is using a different database root than the one you are looking at.
Desk has several historical roots and only one is active.
**Fix:**

```powershell
.\desk.cmd doctor                          # every root, what is in it, which is active
.\desk.cmd status                          # the root the running brain reports
desk\code\.venv\Scripts\python.exe -m scripts.desk_cli list   # prints the file it used
```

Point `DESK_DB_ROOT` at the root that holds your data, or move the data to the active root.
Nothing is deleted by any of these commands.

## Port 7777 is already in use

**Cause:** another brain, a leftover from a crash, or an unrelated process on that port.
**Fix:** `.\desk.cmd status` (it probes the bus, not just the port). If it is a foreign
process, stop it or set `DESK_BUS_PORT` for both the brain and the cockpit.

## Windows SmartScreen blocks the cockpit

**Cause:** the Electron build is unsigned. SmartScreen warns until a binary earns
reputation.
**Fix:** "More info → Run anyway" is the expected path for an unsigned local build. Do not
disable SmartScreen machine-wide. See [security-model.md](security-model.md#build-provenance).

## MT5 orders are rejected — `10027` / "AutoTrading disabled"

**Cause:** AutoTrading is off in that terminal, or the terminal is logged into a different
account than the one Desk thinks.
**Fix:**

```powershell
.\desk.cmd doctor
desk\code\.venv\Scripts\python.exe -m scripts.enable_autotrading --account <account_id>
```

The script attaches to the terminal, reads `terminal_info().trade_allowed`, and — if it has
to — flips the button through UI automation. Three honest caveats: it drives a real window,
so it needs a visible, unlocked desktop (it cannot work over a service session); it can only
act on a terminal it can attach to; and it has been exercised through assisted use rather
than unattended runs, so watch the first invocation on a new machine and confirm the result
in the terminal itself (the AutoTrading indicator turns green) rather than trusting the exit
code alone. If it cannot help, enable AutoTrading by hand — that is a supported path, not a
workaround.

## A strategy template does not appear

**Cause (three different ones, in order of likelihood):**

1. the folder is not in the directory the brain reads. The cockpit shows the exact path under
   **Strategies → Strategy templates**;
2. the template is invalid (bad JSON, unknown schema key, wrong interface version) — the
   cockpit lists the folder and the reason;
3. you have not rescanned. Press **Rescan folder**; the running brain re-reads the directory
   without a restart.

Nothing is dropped silently: an invalid folder is reported both in the cockpit and in the
brain log ([strategies.md](strategies.md#when-a-template-does-not-show-up)).

## A limit/stop entry is rejected on a demo or live account

**Cause:** pending entries are implemented for paper only. The execution bridge has no
limit/stop support yet, and it **refuses** instead of turning your limit into a market fill.
**Fix:** use market entries on demo/live for now. The rejection reason is
`unsupported_order_type` in `strategy.trade_rejected`. Tracked in [roadmap.md](roadmap.md).

## "database is locked"

**Cause:** a second process opened the same SQLite file for writing — usually two brains
against one root, or a script that opened the live `platform.db` while the brain was running.
**Fix:** one brain per root. Stop the other process, or point it at a different root. Do not
delete `-wal`/`-shm` files while a process is running.

## A schema upgrade failed

**Cause:** a migration step raised. Desk is forward-only and transactional: the file stays at
its previous version, so a retry is safe.
**Fix:** read the log line (`schema <db>: step … failed`), fix the cause, restart. Nothing is
half-migrated. `.\desk.cmd doctor` prints each root's schema version.

## The brain log is full of "opening handshake failed"

**Cause:** every readiness probe opens a TCP connection and closes it. Older builds logged
each one at ERROR with a traceback.
**Fix:** current builds filter those aborts (they are a client leaving, not a server fault)
while genuine handshake failures still surface. If you upgraded recently, check the date on
the log lines before assuming the noise is current.

## `pytest` fails on a test marked `local_only`

**Cause:** those tests need a real MT5 terminal, a real broker or the Claude CLI.
**Fix:** run the default marker exclusion — `pytest -m "not local_only"` — or run the
specific test on a machine that has the terminal.

## Claude consults hang or fail

**Cause:** consult-backed strategies call the Claude CLI; without it configured, calls fall
back to `fallback_disabled` (approve) rather than blocking.
**Fix:** install the CLI and log in, or disable `include_admin` and keep
`claude_consults.<type>.enabled` false in the template. The platform never requires a model
to trade.
