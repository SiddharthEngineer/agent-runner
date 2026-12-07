---
name: engineerfamily-browser-qc
description: Run interactive browser QC for an Engineer Family preprod release batch from a laptop or desktop, then report whether the exact tested batch is ready for production.
---

# Engineer Family browser QC

Use the local browser tools in Claude or Codex and an isolated browser profile signed into preprod with the dev test account. Keep sign-in interactive. The browser target is `https://preprod.engineerfamily.net/`. Use synthetic data and keep identity details, cookies and private fixtures out of evidence.

1. Get the Engineer Family release tag, deployed site and component commit IDs, and the set of included PRs. For child changes, the release tag must include the intended production pins in `components.toml`. From the VPS workspace, preview with `make -C ~/src/engineerfamily prod-changes v=<tag>`. Stage the candidate on the VPS with `~/src/agent-runner/scripts/browser-qc-session.sh <tag>` in an interactive terminal. Keep that session open during QC. If the owner already staged it, get the session's tag and commit list from them. Never substitute newer refs during the run.
2. Read the included PRs and their plans. Collect the Human test steps and any browser checks deferred by code review. See which flows overlap and can share setup. Exercise the changed flows, relevant sign-in and permission boundaries with available test accounts, and shared navigation where changes touch it. Record every step as passed, failed or blocked, with a reproducible observation and a PR or plan reference. Use screenshots only when they help explain a visual finding.
3. Confirm the preprod session still represents the staged batch when recording the verdict. If the deployment changed, rerun against the intended batch. If a browser tool, account, fixture or required step is unavailable, mark the affected checks blocked. Never infer a browser pass from HTTP or code review.
4. End the VPS session when testing finishes so preprod goes down. The local browser agent reports the tested tag, commit IDs, PRs and verdict. An owner-requested run with all required checks passing is production approval for that exact batch. The owner ships it from the VPS with `make -C ~/src/engineerfamily prod-release v=<tested-tag>`. A failed or blocked batch needs a fix or missing evidence before release. If changes create a new candidate tag, test that candidate before approving it.

## Before the first step

- Pull every local checkout first (`git pull --ff-only` in agent-runner, engineerfamily and the child repos) so you read the current plans, this skill and the tag's real contents.
- Check the tag: `git log --oneline <previous-tag>..<tag>` in engineerfamily lists what the batch adds. A merged PR isn't in a batch until the runner's `versions sync` has tagged it.
- Check who you are: each app has a "me" endpoint (for Wishlists, `GET /wishlists/api/me`). Record the account's role (admin or not), never its address.
- Check that saves work before you start the steps: a same-origin `POST` from the page's console to a path that doesn't exist should return the app's own 404. A 403 there means every write in the batch will fail. That is one finding, not one per step.

## Working in the browser

- Read pages as text (the accessibility tree) first. Take a screenshot only for layout, colour or images.
- The browser is signed in to three Google accounts: two admins (the dev test account and the owner's own) and one non-admin. To switch, sign out of the site and pick another already-signed-in account on Google's account chooser. Never type a password or a code, and never sign an account out of Google itself. Use the dev test account by default, the non-admin for permission boundaries and joining by invite (instead of a private window), and the owner's account only when a step names it. In reports, name accounts by role, never by address.
- Type only synthetic data: the dev test account's own address where a step says "your email", `example.com` addresses for anyone else, and names starting `QC` (for example `QC Kid`, `QC Gift B`) so leftovers are easy to spot.
- Steps that need the VPS (seed commands), a second account, a phone, email or money are `left_for_you` unless the session provides them. Say exactly what the owner has to run.
- Many shops block link previews and return only the site name. Use a page known to publish Open Graph tags (for example `https://github.com/`) to prove the preview fills the form, and treat a shop's empty preview as allowed.
- Drag-to-reorder lists usually support the keyboard: focus the handle, press Space, an arrow key, then Space. Reload afterwards to prove the order was saved.
- An embedded browser pane may not have clipboard access, so "Couldn't copy" there is not a failure. Mark Copy buttons `left_for_you` on a real browser.
- Check layout at 390 px and at 1280 px wide: the shared header stays on one row with no overlap, the active tab is marked, and the page doesn't scroll sideways (`document.documentElement.scrollWidth` equals the width). Reset the viewport when done.
- Behind Cloudflare, nginx listens on plain HTTP. An app that compares `Origin` with `X-Forwarded-Proto` needs `X-Forwarded-Proto https` from nginx (engineerfamily PR #107).

## QC report

Post one report per batch, on the batch's `qc-ready` inbox issue when there is one, otherwise in the chat:

```markdown
## Browser QC: <tag> (round <n> of <max>)
**Verdict:** approve | changes | blocked
**Batch:** engineerfamily <sha7>, Strelitzia <sha7>, Wordle <sha7>, xmas-gifts <sha7>; PRs <repo>#<n>, …
**Signed in as:** dev test account (admin | member)

| Step | Result | Observation |
|---|---|---|
| <PR>#<n> step 1 | passed / failed / blocked / left_for_you | what you saw, reproducibly |

**Findings:** one line each: what, where, severity (blocks release | cosmetic), suspected file.
**Left for you:** exact commands or actions.
**Test data left on preprod:** what you created.
```

`approve` means every step passed or was left for the owner. `changes` means a step failed because of the batch. `blocked` means preprod, an account or a fixture was unavailable.

## Loop mode

When an inbox issue labelled `qc-ready` hands you the batch (see `agents/plans/qc-loop-*.md` in agent-runner), the runner has already staged it and will tear it down. The owner approved agent staging of preprod on 2026-12-07, so don't ask the owner to stage it.

1. Use the tag, commits, PRs and round from the issue, and check that preprod still serves them.
2. Run the steps and post the report on the issue. Then close the issue, which tells the runner QC is done.
3. For `changes`, push one fix plan per independent finding to the owning repo's base branch, in that repo's plan format, with `**Queue:** yes`. Keep each plan small, cite the report, and give the failing check as its Human test step. Child-app bugs go to the child repo. Cosmetic findings get a plan only if the owner asked for polish in this loop.
4. Never deploy prod, push tags, merge PRs or open a new round yourself. The runner counts rounds and stops after the last one.
