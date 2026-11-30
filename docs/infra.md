# Machine and terminal layout

Desk expects one Windows machine with MetaTrader 5 terminals installed locally. This page
describes the topology it supports and the rules that follow from MT5's own constraints —
not a specific set of accounts.

## One machine, N terminals

MetaTrader 5 allows **one initialisation per process**, and each terminal process is logged
into exactly one account. Desk therefore maps:

```
account_id  ──1:1──  terminal install (portable folder)  ──1:1──  MT5 login
```

That mapping is configuration, not something the platform guesses. The canonical locations
are:

- portable terminal folders under a base directory you choose;
- the default base is `<project>/desk/state/mt5-terminals` (git-ignored);
- the account → terminal path mapping lives in one place in the code
  (`modules/terminal_manager/terminal_paths.py`) so there is a single source of truth.

If a terminal is already running and logged in, Desk attaches to it. It does not log in for
you: `setup_credentials.py` stores the login/password/server per account (DPAPI-encrypted),
and `enable_autotrading.py` flips AutoTrading on through the terminal UI when it is off.

## Processes

| Process | Count | Lifetime |
|---|---|---|
| brain (`desk_run` or `operator`) | 1 | until you stop it or the machine reboots |
| execution subprocess (MT5 bridge) | 1 per demo/live account | restarted by the brain if it hangs or dies |
| cockpit (Electron) | 0 or 1 | you open and close it freely; the brain keeps running |

The brain owns the bus, the gate, the strategies and the paper engine. Closing the cockpit
does **not** stop trading — that is deliberate. Use `desk.cmd stop` for a graceful
shutdown.

## Ports

| Port | Use |
|---|---|
| `7777` | the bus (default). `DESK_BUS_PORT` overrides it; the cockpit and every script read the same variable |
| `5173` | the Vite dev server, **only** in the developer flow (`run_ui.ps1`) |

Both bind to `127.0.0.1`. Never forward them.

## Where state lives

Desk deliberately keeps its data in plain folders you can back up and inspect:

| Path | Contents |
|---|---|
| `<project>/desk/code/desk-data` | databases for the paper pilot (`desk_run`) |
| `<project>/desk/state/operator_dbs` | databases for the operator brain (paper + demo/live) |
| `<project>/desk/state/dbs/credentials.db` | DPAPI-encrypted credentials (one file, shared) |
| `<project>/desk/state/logs` | brain log, cockpit log, per-account execution logs |
| `<project>/desk/state/runtime.json` | what the supervisor started (pid, bus url, log paths) |
| `<project>/desk/state/operator_dbs/instances` | one folder per deployed instance (operator brain) |
| `<project>/desk/strategies` | strategy templates you import |

**The database root is the most common source of confusion.** A brain uses exactly one
root, and there is more than one historical root on disk. If you start the other brain (or
point `DESK_DB_ROOT` somewhere else), the platform looks freshly installed while your data
sits in the other folder. Two tools exist for exactly this:

```powershell
.\desk.cmd doctor          # every root, what is in it, which one is active
.\desk.cmd status          # what is running and whether it is ready
```

`desk-cli` resolves the same way (`--db`, then `DESK_DB_ROOT`, then the running brain,
then the root that holds data) and prints which file it acted on. A read never creates a
database.

## Background operation

```powershell
.\desk.cmd start            # brain, no console window
.\desk.cmd start --ui       # brain + cockpit
.\desk.cmd status           # READY / BOOTING / not answering
.\desk.cmd logs -f          # follow the brain log
.\desk.cmd stop             # graceful: system.shutdown, then wait
```

`desk.cmd` is a wrapper around `desk.ps1` so the command also works from `cmd.exe`, Git
Bash or the Run box. See [troubleshooting.md](troubleshooting.md#deskps1-opens-notepad-instead-of-running) for
why that wrapper exists.

## Maintenance

Automation is opt-in and conservative:

- `setup.ps1` can install a daily watchdog (log archiving, health check) and an optional
  auto-logon task.
- A **scheduled reboot** was removed from the default: it used to fire `shutdown /r /t 120
  /f` as SYSTEM, which force-closed applications and could fire right after a boot. What
  remains is an uptime-based *offer* that refuses while anything is at stake, stops the
  brain gracefully first, and never uses `/f`.
- `.\desk.cmd preflight-reboot` answers "is it safe to restart this machine right now?",
  and blocks on open trades, resting orders, an active crisis, or an unreadable journals DB.

## Backups

`scripts/backup_dbs.py` copies the databases to a dated folder and rotates old archives. It
refuses paths with shell metacharacters and only rotates files matching its own naming
scheme. Back up `desk/state/dbs` (credentials) separately if you do not want to re-enter
credentials after a disk failure — the encrypted file is only usable by the same Windows
user.
