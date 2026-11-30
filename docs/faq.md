# Questions and answers

Short answers to the things people ask first. If an answer here and the code disagree, the
code wins — and that is a documentation bug worth reporting.

## What is Desk, in one sentence?

A local-first platform that runs your MetaTrader 5 strategies on paper, demo or live
accounts, with sizing and compliance enforced by the platform between the strategy and the
broker.

## Is it a bot that trades for me?

No. Desk provides the container: execution, risk sizing, compliance gating, state recovery,
accounting and a cockpit. The strategy — the part that decides *when* — is yours to write or
to import. The bundled templates are research examples, not a signal service.

## Which broker / platform do I need?

MetaTrader 5 on Windows. The execution layer is written against the MT5 Python SDK and
DPAPI, so Windows is required for real orders. Paper trading needs no broker — but the
platform is Windows-first and tested there, so treat "paper on Linux" as untested rather
than supported.

## Do I need a funded account?

No. A paper account is seeded on first run, so you can walk the whole loop — spawn a
strategy, see fills, see analytics — before touching a broker. Demo accounts are the next
step, and they need a broker's demo credentials.

## Can I run several accounts and strategies at once?

Yes. One brain can host many strategy instances across many accounts; each demo/live account
gets its own execution subprocess so an MT5 hang is contained. Paper instances share the
in-process fill engine.

## What happens if the brain crashes mid-trade?

Open trades are rehydrated from the journals database at start. The broker is the source of
truth for open positions, and a boot reconciliation compares them against what the platform
believes. An orphan — open at the broker, unknown to the platform — is reported; on a **live**
account it is also closed with a critical alert rather than left to linger, while on demo it
is reported only. If the journals hold no rows for that account at all, the platform treats
the positions as *unknown* rather than *orphan* and closes nothing: reading the wrong
database is the likelier explanation, and closing on that basis is the worst possible
reaction.

## Will closing the window stop trading?

No. The cockpit is a display and command surface. Use `desk.cmd stop` for a graceful
shutdown; it asks the brain over the bus and only terminates the process if it hangs.

## Does it phone home?

No telemetry. Outbound traffic is limited to what you configure: the broker terminal,
optionally a public economic calendar, optionally a Telegram bot, and optionally the Claude
CLI if you enable the admin module. See
[security-model.md](security-model.md#network-egress).

## Where are my credentials stored?

In a local SQLite file, encrypted per-user with Windows DPAPI. They are not stored in the
repository and not exposed over the bus by default.

## Can I use my own strategy?

Yes — drop the folder in the strategies directory and press **Rescan folder**. The full
contract is in
[STRATEGY_TEMPLATE_GUIDE.md](../desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md); the operational
steps are in [strategies.md](strategies.md).

## Can I sell my strategies?

The licence does not claim rights over what you write. Restricted use applies to the platform
itself: you may not repackage Desk as a competing product. See [LICENSE](../LICENSE). If you
contribute code, the CLA keeps the project able to maintain a single canonical version.

## Why is the UI showing "paper — statistics only"?

Because a paper fill is a simulation. It tells you about the strategy's edge, not about money
made. The demo table is where broker-produced fills appear, and live is where real money is.

## Why does Analytics not judge my strategy?

By design. The platform *describes* — status, sample size, drift against the research
baseline — and you decide. A tool that declares strategies good or bad is making a promise it
cannot keep.

## Why did my order get rejected?

The rejection reason is explicit. The common ones:

| Reason | Meaning |
|---|---|
| `crisis_locked` | a crisis lock is active |
| `dd_daily_breach` / `dd_total_breach` | the account's daily or total drawdown budget would be exceeded |
| `balance_below_min` | the account balance is under the profile's minimum |
| `news_restricted` / `news_unavailable` | a restricted window is open, or the calendar is stale (fails closed) |
| `weekend_closed` | the account must be flat into the weekend |
| `account_state_missing` / `account_state_stale` | the platform cannot price this account right now, so it refuses |
| `open_risk_breach` | the portfolio open-risk budget would be exceeded |
| `spread_too_wide` / `quote_stale` | market conditions at the moment of the signal |
| `gate_ticket_missing` / `_invalid` / `_expired` / `_mismatch` | the signal did not come from a handle that ran the gate |
| `unsupported_order_type` | limit/stop entry on demo/live (paper only for now) |
| `insufficient_margin` | the broker would refuse it; the executor refuses first |

## Is it free?

Yes, for normal use — including commercial use and trading your own money. The licence
(PolyForm Perimeter 1.0.1) only restricts repackaging Desk as a competing product.

## Can I use Desk commercially?

Yes. A company may run Desk on its own machines and accounts, change it, and keep those
changes private. What the licence does not allow is selling a product that *is* Desk: no
repackaging it as-is, no folding it into a competing trading platform, no hosting it as a
service that offers the same value. Trading profits, and strategies you write, are yours.
See [LICENSE](../LICENSE) for the exact text.

## Why Windows only for live trading?

MT5's Python integration, the terminal automation and DPAPI are Windows-specific. The
platform is designed local-first; a Linux live path would need a different execution layer,
not a port.

## Can I contribute?

Yes — see [CONTRIBUTING.md](../CONTRIBUTING.md). Bug reports with a failing test are the most
useful thing you can send.

## Something is broken. Where do I look?

[troubleshooting.md](troubleshooting.md) first; then `desk.cmd doctor` and the brain log
(`desk.cmd logs`). If it looks like a security issue, report it privately per
[SECURITY.md](../SECURITY.md) instead of opening an issue.
