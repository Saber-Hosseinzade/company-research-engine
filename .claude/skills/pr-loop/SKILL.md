---
name: pr-loop
description: After opening a PR or pushing to one, wait for CI and the claude-review comment, fix the findings, push, and repeat until the checks pass and the review has nothing left to fix; then tell the user the PR is ready for their review and merge. Use after every `gh pr create` and every push to a PR branch.
---

# Drive a PR to ready-to-merge

Run this after opening a PR and after each push to it. A person still approves every push (the
approval-gate hook asks) and merges the PR; this loop never merges.

1. **Wait for CI on the latest commit.** `gh pr checks <n> --watch --interval 30` (Bash timeout
   600000; run it again if it times out). Note the head SHA: `gh pr view <n> --json headRefOid`.
2. **Read everything new.** The claude-review comment for the latest push (newest comment by
   `claude`, created after that push), any human comments and reviews, and inline comments
   (`gh api repos/{owner}/{repo}/pulls/<n>/comments`). If the review check passed but posted no
   comment, say so to the user; do not treat silence as approval.
3. **Fix the findings.** Bugs, security and compliance findings: fix them. Nits: fix them too, unless
   the fix is wrong or outside the PR's agreed scope; then reply on the PR with one line saying why
   and list it for the user. A failing check: read its log (`gh run view <id> --log-failed`) and fix
   the code, not the test. Bugs are fixed test-first, as in `/bugfix`.
4. **Verify and push.** `make check`, `make typecheck`, `make test` (plus `make evals` when
   `CLAUDE.md` or `.claude/` changed). Commit, push to the same branch, and update the PR
   description when what changed or how it was measured changed. Then go back to step 1.
5. **Stop and ask the user** when a finding needs their decision (scope, design, cost), when the
   same finding comes back after a fix, or after 3 rounds without converging.
6. **Report** when every check on the head SHA passed and the latest review has no finding left to fix
   (only ones answered on the PR). Review findings never block a merge (`REVIEW.md`); this bar is the
   loop's own, so it hands over a clean PR. Tell the user here, in one message: `PR #<n> is ready for
   your review and merge`, the rounds taken, what was fixed, what was answered instead of fixed, and
   the check results. The merge decision is theirs. Record the PR state in `PROJECT_CONTEXT.md`.

Notes: a PR that changes `.github/workflows/claude-review.yml` gets no review (the action must match
`main`) and still shows pass; tell the user the review is missing. The `evals` check can take several
minutes.
