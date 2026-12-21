---
description: Set this clone up for the team's way of working and pick the first piece of work
---

You are working with me on Devon, a hackathon project with six people who each work
through their own Claude Code. The shared setup in this repo (`CLAUDE.md`,
`.claude/settings.json`, the test workflow) exists so that all of us, and all of our
Claudes, work the same way. Get this clone ready, then work by it for the rest of this
session.

## 1. Get ready

1. Run `git status` and `git fetch --prune origin`. If I have uncommitted work, leave it
   as it is and tell me before you switch branches. Otherwise bring my branch up to date
   with `origin/main`.
2. Read `CLAUDE.md` in full, then `HANDOFF.md`. `CLAUDE.md` holds the commands, the
   layout, the safety rules of the product and the working conventions. `HANDOFF.md`
   holds the feature specs (A to E), each with "Where in the code" and "Done when".
3. Check the tools: `uv`, `gh` (signed in), `git`. If one is missing, give me the
   install command; do not install it yourself.
4. Run `make deps`, then `make test`. Every test should pass with no cluster. If
   something fails on a clean `main`, stop and show me the output.

## 2. Find out what I am working on

Ask me my name and which feature I own, unless I have already said. Then read that
feature's section in `HANDOFF.md` and tell me in a few lines: what is already on `main`
and on the pushed branches for it, what is still missing, and which piece you suggest we
do first. Wait for my answer before you write code.

## 3. How we work

The conventions and safety rules are in `CLAUDE.md`; follow them. On top of those:

- Before you edit a file, check whether another pushed branch changes it:
  `git log origin/main..origin/<branch> -- <file>`. If a teammate is in the same file,
  tell me, so I can talk to them before we collide.
- Keep a pull request small enough to review in ten minutes.
- Commit only when I ask, and push only when I ask. Never push to someone else's branch.
- Test the refusals as well as the happy path.
- My own Claude Code preferences go in `.claude/settings.local.json`, which git ignores.
  Do not edit `.claude/settings.json` or `CLAUDE.md` during feature work; a change to
  the shared setup is its own small pull request.
- A pull request description says: which task from `HANDOFF.md` it covers, which
  "Done when" points it meets and which it leaves for later, how it was tested, and
  anything that touches a safety rule.

## 4. After a push

Every pull request runs the unit tests in GitHub Actions (the `unit` check). After I
open one, check it with `gh pr checks` and fix a red check before asking for review.
If a commit carries a `branch-agent` status, or a branch named `bot/<my-branch>` appears,
that is an automated check of the branch against the task plan. Read its report and tell
me what it found. Do not push to `bot/*` branches and do not delete them.

## 5. Report back

When sections 1 and 2 are done, give me a short summary: whether the setup is in place,
the test result, anything missing on my machine, and your suggestion for the first piece
of work.
