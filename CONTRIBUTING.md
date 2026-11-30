# Contributing to Desk

Thanks for taking the time to help. Desk is a trading platform, so the bar for
correctness is higher than for a typical side project: a bug can place the wrong order.
Please read this before opening a PR.

## Before you start

- **Open an issue first** for anything bigger than a typo or a small bug fix. The
  v2 doctrine is *hardening, not new platform features*: discuss the direction before
  building it.
- Never include credentials, account numbers, server names, `.db` files, or logs with
  personal data in an issue or PR.
- Security issues go through [SECURITY.md](SECURITY.md), not the public tracker.

## Development setup

```powershell
cd desk\code
uv sync --extra dev
.venv\Scripts\python.exe -m pytest -q -m "not local_only"
```

UI:

```powershell
cd desk\code\ui
npm ci
npm run lint        # tsc --noEmit
npm test            # vitest
npm run build:bundle
```

`setup.ps1` does the same thing end to end and is the reference for a fresh install.

## What we run before merging

| Check | Command |
|---|---|
| Python tests | `pytest -q -m "not local_only"` |
| Python lint | `ruff check .` |
| Python format (your files) | `ruff format <path>` |
| Renderer types | `npm run lint` (in `desk/code/ui`) |
| UI tests | `npm test` |
| UI build | `npm run build:bundle` |
| Electron types | `npx tsc -p tsconfig.electron.json --noEmit` |

CI gates `ruff check .` and the Python tests, plus the full UI job. A repo-wide
`ruff format --check` is not gated yet: the tree predates the current formatter, so
run `ruff format` on the files you touch rather than reformatting the world in a PR.

## Style

- Python: `ruff` (line length 100, double quotes). Type hints on public functions.
- TypeScript: strict mode, no `any` unless it is at an IPC boundary.
- Tests: name the behaviour, not the implementation. Prefer one focused test over a
  broad fixture. Async tests use `pytest.mark.asyncio`.
- Docs: Dutch/English mix is fine in `documentation/`; code comments and public docs
  are English.
- Keep the gatekeeper doctrine intact: the UI never sizes or places trades. If a
  change needs that, it is a design discussion, not a PR.

## Commits and PRs

- Conventional commits (`fix(ui): …`, `feat(desk): …`, `docs: …`).
- One logical change per PR. Include the verification you ran in the PR description.
- Reference the issue (`Closes #123`).
- By opening a PR you agree to the [CLA](CLA.md).

## Contributor License Agreement

Desk keeps a single licensing story. To accept a contribution we need the rights to
use, modify, distribute and **relicense** it (now or in the future). That is what the
CLA grants — you keep your copyright, and you grant the project a broad licence.

To sign: add this line to your first PR description:

```
I have read the CLA and I agree to it.
```

We will ask for it once per contributor.
