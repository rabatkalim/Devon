# Devon handoff

Everything a teammate needs to pick up Devon: where things stand, how to run it, and what we build at the hackathon.

## Where things stand

Devon works end to end on a kind cluster:

```
detect → triage → investigate (1 model call) → validation gate → PR → human approves → ArgoCD applies → verify → resolve | revert + escalate
```

| | |
|---|---|
| Code | [rabatkalim/Devon](https://github.com/rabatkalim/Devon), branch `main` |
| Manifests | [rabatkalim/devon-gitops](https://github.com/rabatkalim/devon-gitops) (private). ArgoCD syncs `apps/`; runbooks and postmortems live in `runbooks/` |
| Design | [design/DESIGN.md](design/DESIGN.md): every component, the lifecycle, permissions, failure handling, interfaces |
| Picture | [media/devon.png](media/devon.png) |
| Tests | `make test`: about 560 unit tests, no cluster needed. `make scenarios`: every fault end to end (needs a cluster and a running agent) |

## Run it

1. Do the [TODO list in the README](README.md#todo-before-the-first-run). The one that blocks everything is a **GitHub token with access to `rabatkalim/devon-gitops`**: the current one can't see the repo.
2. `cp .env.example .env` and fill it in.
3. `./run.sh` deploys everything to the cluster your kubectl points at, then starts the agent. Or `make up` to create a kind cluster first, then `make agent`.
4. Scoreboard: http://localhost:8088. Break something: `uv run devon-chaos inject oom-limit`, or `make barrage`. Back to baseline: `make reset`.

Known gaps: `run.sh` hasn't had a full run against a cluster yet. Set `API_TOKEN` before the scoreboard is reachable from other machines.

### Landed after the plan (2026-12-21)

| Feature | Flag / command | Code |
|---|---|---|
| C. Simulation (A2-1, A2-2, D1-1..D1-4) | `SIMULATE=true`, needs `infra/rbac/sim.yaml` + `make kubeconfigs` | `agent/simulate.py`, gate check 7. Kyverno replaced by a built-in ValidatingAdmissionPolicy |
| D. One Devon per namespace (A2-3, D2-2..D2-6, F-5) | `./run.sh --in-cluster`, `make shop` to add `shop/` to the gitops repo | `deploy/devon`, `Dockerfile`, `infra/gitops-seed/shop`, `/` (choose a Devon) |
| E. Eval (A2-4) | `make eval RUNS=3` | `tests/eval/harness.py` |
| Extra agents for important incidents | `MULTI_AGENT=true` | `agent/review.py`: a blind diagnostician and a skeptic; plain code judges. Not yet run with a real model |
| Immunity: check developers' PRs before merge | `PREMERGE=true`, needs the same identity as the simulation, plus *Commit statuses* write on the token | `agent/premerge.py`, `devon-chaos propose`, scoreboard list |
| Hardening | `API_TOKEN`, `WEBHOOK_TOKEN` | Gate path checks, git recovery, orphan-PR closing, retry after Devon's own failures |

Not yet run live: the pre-merge check, the simulation and the in-cluster Devons need a cluster run; the eval needs the real GitHub token (P1).

---

## Hackathon features

The features, in the order we should build them (D runs in parallel with A–C; E is a stretch goal). **The decisions below are agreed:** Trust still goes through a PR and is earned per fix; PVC size stays a YAML fix and PVC deletion is never automatic; the simulation runs in a sandbox namespace on the same cluster. Each step is usable on its own, so we can stop at any point and still demo.

| # | Feature | Why it matters | Size |
|---|---|---|---|
| A | Trust / NoTrust modes | Shows a dial between autonomy and control; small change to the existing approval step | S |
| B | Quick fixes (cluster actions) | Covers problems that aren't YAML: a wedged pod, a failed Job | M |
| C | Simulate the fix before proposing it | Devon proves its diagnosis and its fix before anyone sees them, and it's what makes Trust safe | L |
| D | One Devon per namespace | Runs in the cluster with namespace-only permissions, like production; shows it scales | M |
| E | Eval harness (stretch) | Turns "we will measure" into real numbers: diagnosis accuracy and time to fix per fault | M |

**Who does what, task by task:** [design/hackathon-plan.xlsx](design/hackathon-plan.xlsx) (Hebrew): roles and owners, 37 tasks with what to do, which files, how you know it's done, dependencies and a status column, plus a plain-language sheet on what the DevOps work is.

A and B are independent, so two people can start them at once. C plugs into the gate, and A's Trust rule uses its result.

### A. Trust / NoTrust modes

**What it does**

| | NoTrust (default) | Trust |
|---|---|---|
| YAML fix | Open the PR, wait for approval, merge, verify | Open the PR and **merge it right away**, verify, report what was done |
| Cluster action (feature B) | Ask on the Telegram card, act if approved | Act right away, then report |
| Fix didn't help | Revert, escalate | Same |

**Decisions, and why**
- **Trust still opens a PR, then merges it.** Same code path, same record in git, same revert. Pushing straight to `main` would lose the PR as the audit trail.
- **Trust is earned per fix, not given globally.** Auto-apply only when all hold: the gate passed, the simulation passed (once C exists), `risk == low`, and confidence ≥ `TRUST_MIN_CONFIDENCE` (0.85). Anything else falls back to NoTrust for that incident, and the card says why.
- **Kill switch.** Approvers can switch modes at runtime: `/trust` and `/notrust` in Telegram, plus a toggle on the scoreboard. A restart goes back to the mode in `.env`.
- **Limits stay on in Trust mode:** the allowlist, `MAX_PRS_PER_HOUR`, and the blast-radius check. Add a separate cap, `TRUST_MAX_AUTO_PER_HOUR` (3), after which Devon asks again.

**Where in the code**
- `agent/config.py`: `devon_mode: str = "notrust"`, `trust_min_confidence`, `trust_max_auto_per_hour`.
- `agent/manager.py` `_pipeline`: before `request_approval`, if the mode and this fix qualify, record `approver="devon (trust)"` and go straight to `_apply_and_verify`. Store the mode on the incident.
- `agent/notify/telegram.py`: add a `CommandHandler` for `/trust`, `/notrust` and `/mode` (approvers only), and a "applied automatically in Trust mode" message.
- `agent/server.py` and `scoreboard/index.html`: `GET`/`POST /api/mode`, a mode badge, and an auto-applied marker per incident.
- Postmortem: say whether it was auto-applied.
- Tests: a manager test for each fallback reason (low confidence, risk, simulation failed, cap reached).

**Done when** the same `oom-limit` fault is fixed without a tap in Trust mode and with one in NoTrust mode, and `/notrust` takes effect on the next incident.

### B. Quick fixes (cluster actions)

Some fixes aren't a manifest change: a pod wedged while its siblings are fine, a failed Job blocking things, evicted pods piling up. Devon gets a small, fixed set of **cluster actions** next to its YAML fixes.

**What counts as a quick fix, and what doesn't**

| Action | Allowed | Why |
|---|---|---|
| Delete one pod (its controller recreates it) | Yes | Doesn't change the declared state; ArgoCD has nothing to undo |
| Delete a failed Job / evicted pods | Yes | Cleanup only |
| Increase PVC size | **No, stays a YAML fix** | The PVC is in git, and ArgoCD self-heal would undo or fight a direct edit. Devon already does this through a PR (`pvc_size`) |
| Scale, edit env, change image | **No, stays a YAML fix** | Same reason: it's declared in git |
| `kubectl rollout restart` | No | It patches the pod template; ArgoCD sees drift and rolls again. Delete pods instead |
| Delete a PVC | **Never automatic, not even in Trust** | Destroys data. At most, Devon suggests it as text for a person to run |

The rule: **if it's declared in git, fix it in git; if it's runtime state, an action may fix it.**

**How approval works**
- Action only: NoTrust shows a Telegram card ("Delete pod `api-7b5…`: wedged, the other 2 replicas are healthy") with Approve / Reject. Trust acts, then reports. No PR, since merging would change nothing.
- YAML fix plus an action: one PR. Its description has an "After merge, Devon will:" section listing the actions, which run after ArgoCD syncs.
- Every action is logged: a step on the incident, and a line in the postmortem.

**Where in the code**
- `agent/actions.py` (new): `ACTIONS = {"delete_pod", "delete_failed_job", "delete_evicted_pods"}`. A deterministic allowlist like `gate/allowlist.py`: only in watched namespaces, only pods owned by a controller, never more than one pod per workload at a time, never the last ready replica.
- `infra/rbac/agent.yaml`: a third identity, `devon-actor`, with `delete` on `pods` and `jobs` in `demo` and nothing else. Wire it into `infra/kubeconfigs.sh`.
- `agent/llm/prompts.py`: add `"actions": [{"type": "delete_pod", "target": "Pod/…", "reason": "…"}]` to the `INVESTIGATE_AND_FIX` output, with rules for when an action fits.
- `agent/manager.py`: an action-only path (card → act → verify) and actions after merge for mixed fixes.
- `chaos/cli.py` + `demo-app/app.py`: a fault that needs an action. Suggestion: a `/chaos/wedge` endpoint that makes one api pod fail readiness while staying alive, so the fix is to delete that pod. The chaos tool calls it on one pod.
- Tests: allowlist tests (last replica refused, PVC delete refused), plus a scenario for the wedge fault.

**Done when** the wedge fault is fixed by deleting exactly one pod, after a tap in NoTrust mode and without one in Trust mode, and a request to delete a PVC is refused.

### C. Simulate the fix before proposing it

Before a person (or Trust mode) sees a fix, Devon runs it in a sandbox:

1. **Reproduce.** Deploy the current `main` (the broken state) into a throwaway namespace and confirm the same symptom appears. This proves the diagnosis.
2. **Fix.** Apply the proposed fix there and confirm the symptom is gone and the workload is healthy.
3. **Loop.** If either step disagrees, the result goes back to the model as feedback, exactly like a failed gate check today (at most `MAX_FIX_ATTEMPTS`). Only a fix that passes goes to approval.

**Matching production, honestly.** A perfect copy isn't possible: traffic, data in volumes and node capacity won't match. For our faults it doesn't need to be. Almost all of them come from config (image, limits, config keys, probes, selectors, network policy), so the same manifests reproduce them. The card says what was and wasn't simulated.

**Options for the sandbox**

| Option | Pros | Cons |
|---|---|---|
| **Namespace on the same cluster** (recommended) | Fast (about 1 min), same nodes and images, no new tools | Shares node capacity; cluster-scoped objects can't be copied |
| vcluster in the same cluster | Closer isolation, its own API server | Another tool to install and debug at the hackathon |
| A separate preprod cluster | Real isolation | Slow to sync, and "matches prod" becomes a second problem |

**Where in the code**
- `agent/simulate.py` (new): render `apps/` with kustomize (current, then with the fix), rewrite the namespace to `devon-sim-<incident>`, apply with a new `devon-sim` identity, run the existing `scan()` plus probes for a short window (`SIM_WINDOW_S`, about 60 s), return `reproduced` and `fixed` with evidence, then delete the namespace.
- `agent/gate/validate.py`: check #7 `simulation`, skipped (and shown as skipped) when `SIMULATE=false`.
- `infra/rbac/`: `devon-sim` may create and delete namespaces labelled `devon.dev/sim=true` and write only inside them. A small Kyverno policy enforces the label and name prefix.
- Approval card and PR body: the reproduce/fix result, the time it took, what wasn't simulated.
- Cleanup: a sweep deletes `devon-sim-*` namespaces older than 10 minutes, in case the agent dies mid-simulation.
- Tests: unit tests for the namespace rewrite; scenarios assert `reproduced=true, fixed=true` for each config fault.

**Done when** `oom-limit` shows "reproduced in sandbox: OOMKilled; with fix: healthy for 60 s" on the card, and a deliberately wrong fix is caught in the sandbox and corrected before anyone sees it.

**Risks:** the simulation adds about a minute per incident (acceptable; show it on the scoreboard). `unschedulable` behaves the same in the sandbox, which is fine. `pvc-fill` and the app bug won't reproduce faithfully, so the card says "not simulated" for those.

---

### D. One Devon per namespace

Today one Devon runs on a laptop and can read the whole cluster (read-only, no Secrets; it was never admin). Production-style: Devon runs **inside the cluster**, one instance per namespace, each with a `Role` in its own namespace only.

- **Agent in the cluster:** a Docker image and a Helm chart (`deploy/devon/`), one release per watched namespace, all in `devon-system`.
- **Agent code:** use the in-cluster config when there's no kubeconfig; `NAMESPACE_SCOPED=true` skips cluster-level watches (nodes) it has no permission for; probes come from config instead of the hard-coded list; every message names its Devon (`[devon/shop]`).
- **A second namespace, `shop`:** its own folder `shop/` in `devon-gitops` (leave `apps/` as it is) and its own ArgoCD Application.
- **Alert routing:** Alertmanager routes by namespace to the right Devon's webhook.
- **Fleet view:** one page showing every Devon's incidents.
- **Out of scope for the hackathon:** cluster-level resources (nodes, volumes) and incidents that cross namespaces. Each Devon escalates what it can't see; a read-only "platform Devon" and coordination between Devons come later.

**Done when** Devon for `demo` and Devon for `shop` run side by side, each fixes a fault in its own namespace, and each gets a 403 on the other's.

### E. Eval harness (stretch)

A script that runs every catalog fault N times through the real loop and records: correct diagnosis, correct fix, time to fix, tokens. The output is a table for the closing slide. Start once C works.

## Demo story with the new features

1. NoTrust: inject `oom-limit`. The card shows "reproduced in sandbox; fixed in sandbox". Tap Approve. Resolved.
2. Inject the wedge fault. Devon proposes deleting one pod. Tap Approve. Resolved.
3. `/trust`. Run `make barrage`. Devon fixes the low-risk faults on its own and reports each one. The app-bug fault is still escalated to a person: Trust doesn't mean careless.
4. `demo` and `shop` side by side in the list of Devons: two Devons, each limited to its own namespace.
5. Numbers: diagnosis accuracy and time to fix from the eval, and NoTrust vs Trust.

## Things to update when the features land

- README "Safety" and DESIGN.md sections 4, 8 and 9: Trust mode, the new identities (`devon-actor`, `devon-sim`), the simulation check, and Devon running in the cluster per namespace.
- The architecture image (`media/devon.png`): a Trust/NoTrust switch and the sandbox. Two arrows in the current image are also slightly off: "rejected → retry" should go from Approve back to Investigate, and "still broken → git revert" should start at Verify.
