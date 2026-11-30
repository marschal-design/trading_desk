# Roadmap and known gaps

This is the honest list. Everything here is either not built, built for one path only, or
deliberately out of scope. It is short on purpose — a roadmap that lists everything is a
wish, not a plan.

## Not built yet

| Gap | What it means today | What closing it takes |
|---|---|---|
| **Pending entries on demo/live** | LIMIT/STOP entries queue and fill on **paper** only. The execution bridge has no limit/stop support, so it rejects such a signal (`unsupported_order_type`) instead of filling it at market. | Order type + price + expiry in the broker seam (`order_send`), cancel/modify routing, and the candle-driven trigger logic the paper engine already has |
| **Signed installer** | The cockpit is unsigned; SmartScreen warns on first launch. | A code-signing certificate, `CSC_LINK`/`CSC_KEY_PASSWORD`, and a release with the signed artifacts |
| **Process identity on the bus** | Tickets prove a signal came from a handle in this brain, but any local process that can read the brain's environment can mint its own. | A connection-identity registry in the bus (per-process credentials issued at spawn) |
| **Containment of a bad strategy** | Strategies run in-process; one that blocks the event loop stalls the brain. | Out-of-process strategy execution with supervision — a significant redesign, not a patch |
| **AI consults as a first-class decision layer** | Claude consults work (pre-trade, active-trade) but they are an optional call a strategy makes, with no shared governance, no cross-strategy memory and no review trail beyond the audit rows. | Redacted consult records with governance, a per-strategy consult budget, and a decision record that Analytics can show next to the trade |
| **Multi-user / remote** | Not supported, and not planned: the bus has no authentication and binds to loopback. | Would require authentication, per-user isolation, and a different threat model |

## Documented by design (no change planned)

- **The bus is not a trust boundary.** Documented in
  [security-model.md](security-model.md); the executors validate instead of trusting.
- **No telemetry.** Outbound connections are only the ones you configure.
- **One machine, one user, Windows.** MT5, DPAPI and the packaged cockpit are Windows-only;
  the Python platform is portable but the execution path is not.
- **Analytics describes, it does not decide.** There is no "strategy approved" verdict; the
  platform shows what happened and you judge it.

## Known rough edges

Smaller things that are worth knowing rather than fixing immediately:

- **Paper sizing is pass-through** in the paper-pilot brain (`desk_run`): strategies use
  their own `lots` so research results stay comparable. The operator brain sizes everything
  from risk%. This is deliberate and documented, but it surprises people.
- **`pause` is `stop`** (with `state.json` kept). It is not a live "hold signals" mode.
- **The cockpit closing does not stop the brain.** Intentional; use `desk.cmd stop`.
- **Acceptance dry-run needs replay data.** `acceptance_run --mock` needs `<INSTR>_D1.csv`
  and `<INSTR>_M15.csv` in a folder you point it at; there is no exporter for those, they
  come from a research export.
- **The dev UI flow (`run_ui.ps1`) and the packaged flow (`desk.cmd start --ui`) differ.**
  The first uses a Vite dev server and rebuilds on the fly; the second loads the built
  bundle.

## How these are tracked

Each item above either has a test that documents the current behaviour (so a change is
visible in review) or is stated in the docs where a user would hit it. The pre-publication
audit that produced this list is archived privately; every critical and high finding from it
is fixed and covered by a regression test. See
[security-model.md](security-model.md#how-this-was-audited).
