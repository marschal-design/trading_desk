## What and why

<!-- The problem, not just the patch. Link the issue: Closes #123 -->

## What changed

-

## Verification

<!-- Paste the commands you ran and their outcome. -->

- [ ] `pytest -q -m "not local_only"`
- [ ] `ruff check .` / `ruff format --check .`
- [ ] `npm run lint` + `npm test` + `npm run build:bundle` (in `desk/code/ui`)
- [ ] Manual check of the affected flow (describe it)

## Risk

<!-- Trading impact? Gatekeeper/risk path touched? Migration needed? -->

- [ ] I did not change the sizing/risk gate, or I explain the change above.
- [ ] No credentials, account numbers, or personal data in this PR.

## Checklist

- [ ] One logical change; docs updated where behaviour changed.
- [ ] I have read the CLA and I agree to it. <!-- required once per contributor -->
