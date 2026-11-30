# Security policy

## Supported versions

Only the `main` branch is supported. Desk is pre-1.0; fixes land on `main` and there
are no maintained release branches yet.

## Reporting a vulnerability

Please **do not open a public issue** for a suspected vulnerability.

Use GitHub's private reporting instead: **Security → Report a vulnerability** on this
repository (private security advisory). Include:

- what you expected vs what happened,
- the smallest reproduction you can manage,
- the affected file/version (commit SHA),
- whether the bug is reachable without local admin rights.

You will get an acknowledgement as soon as possible. This is a spare-time project, so
please allow a reasonable window before disclosing publicly.

## Threat model (what Desk assumes)

Desk is a **single-user, local-first** application. The security model is built around
that assumption:

- The bus listens on `127.0.0.1` only and has **no authentication**. Anyone who can run
  code on the machine can talk to it. Never bind it to a public interface, never
  port-forward it, and keep the host firewall closed for it. Because of that, the bus is
  not a trust boundary *between local processes*: the executor re-validates what it
  executes (size, stop geometry, arming) rather than trusting the publisher.
- **Gate tickets**: sizing and the compliance gate (drawdown, news, weekend, crisis) run
  in the strategy's `BusAccountHandle`, so every open signal carries an HMAC ticket over
  the exact order, signed with a secret generated per brain boot and shared only with the
  executors (in-process for paper, `DESK_GATE_SECRET` for each execution subprocess). The
  paper engine and the demo/live bridge refuse a signal without a valid, unexpired ticket
  that matches the payload field for field, so a process that merely knows the topic name
  cannot order a size the platform never approved.
  This is *proof of a gate run*, not isolation: a local process that can read the brain's
  environment can mint its own tickets. On `desk_run`/`operator` the secret is always
  set; `scripts/execution_runner` refuses to start without it unless you pass
  `--allow-unverified-signals` for a deliberate debug session.
- The Electron renderer is sandboxed (`contextIsolation`, `nodeIntegration: false`,
  `sandbox: true`). All bus access goes through a typed preload bridge, the main process
  refuses navigation/window creation outside the app origin, and only an allow-listed set
  of topics can be published from the renderer.
- Broker credentials are stored with **Windows DPAPI** (per-user). They are **never**
  returned over the bus: `cred.get` is disabled unless a brain explicitly opts in
  (`allow_bus_get`), because replies are broadcast to every subscriber of the response
  topic. In-process consumers use `CredentialManager.get()`.
- `crisis.lock` and the audit log are the safety trail. The compliance gate reads the
  lockfile at boot and on every decision, so a restart during a crisis stays locked.
- There is **no telemetry**. Outbound connections are only the ones you configure:
  broker/MT5, the optional news/calendar source, the optional Telegram bot, and — if you
  enable `include_admin` — the **Claude CLI** (`claude -p`), which sends the prompt plus
  the platform context the admin winglet composes (audit findings, instance/account
  summaries) to Anthropic under your own Claude account. Disable `include_admin` if that
  egress is not acceptable.

## Out of scope

- An attacker who already has your Windows user account or local admin.
- Broker-side or MetaTrader-side compromise.
- DPAPI itself (we rely on the Windows implementation).
- Running Desk on a multi-user machine or exposing it to a network.

## Build provenance (unsigned)

The cockpit is distributed as an **unsigned** Electron build. Windows SmartScreen will
warn on first launch ("Windows protected your PC") until the binary earns reputation;
that is expected and documented in the README quickstart. Signing proves who built a
binary — it does not make the app safer at runtime, which is why the renderer is
sandboxed either way. If a release ever claims to be signed, verify the certificate
before trusting it: see [docs/security-model.md](docs/security-model.md).

## Hardening checklist

- Run Desk as a standard user; only the one-time watchdog install needs elevation.
- Keep the bus on `127.0.0.1` (`DESK_BUS_HOST`), and do not add port forwards.
- Use demo accounts while evaluating; live credentials should be dedicated to Desk.
- Keep `desk/state/` out of any backup that is not encrypted.
- Review `logs.audit` after any crisis event (`docs/LOGDESIGN.md`).

## What we will never ask for

We will never ask you to paste a password, a `.db` credential file, or a Telegram bot
token into an issue. Redact account numbers and server names in screenshots.
