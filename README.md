# devon: Self-Healing Kubernetes Agent

An AI agent that notices when a workload breaks, finds the change that broke it, and opens a fix as a pull request. A human approves the fix in Telegram, ArgoCD rolls it out, and the agent checks that the problem is gone. If it isn't, the agent reverts its own fix.

```
detect → diagnose ("what changed?") → fix as PR → human approves (Telegram) → ArgoCD applies → verify or revert
```

![Devon architecture: the incident lifecycle from detect to close, the technology behind each stage, the kind cluster, the agent's stack and the closed-network swaps](media/devon.png)

**New to the project?** Read [HANDOFF.md](HANDOFF.md): current state, how to run it, and the hackathon plan.

**Full design:** [design/DESIGN.md](design/DESIGN.md) covers every part of Devon and how it interacts with the cluster, git, the LLM, Telegram and the people approving fixes, with diagrams.

| Repo | Contents |
|---|---|
| [rabatkalim/Devon](https://github.com/rabatkalim/Devon) | This repo: agent, chaos harness, scoreboard, demo app, platform |
| [rabatkalim/devon-gitops](https://github.com/rabatkalim/devon-gitops) | Demo manifests (`apps/`, synced by ArgoCD) and runbooks/postmortems |

Built for an "AI Agents" hackathon. The end goal is to run it on a **closed network**, with open-weight models served by Ollama.

## TODO before the first run

Things only a person can do. Tick them off as the team finishes them.

- [ ] **GitHub token for the gitops repo.** Create a fine-grained token with access to `rabatkalim/devon-gitops`: *Contents* read/write and *Pull requests* read/write. Put it in `.env` as `GITHUB_TOKEN`. The agent uses it to push fix branches, open/merge PRs, push reverts and postmortems; `run.sh` also gives it to ArgoCD, because the repo is private.
- [ ] **LLM API key.** A Groq key in `.env` as `LLM_API_KEY` (or point `LLM_BASE_URL` at Ollama). Without it detection still works, but no incident gets diagnosed. No key yet? See [No API key yet?](#no-api-key-yet).
- [ ] **Telegram bot (optional).** Create a bot with @BotFather, add it to the team chat, and set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_APPROVERS` (numeric IDs are safer than @usernames). Leave them empty to approve on the scoreboard page instead.
- [ ] **Collaborators.** Everyone who runs the demo or the chaos harness needs push access to `rabatkalim/devon-gitops`, or uses the shared token.
- [ ] **Cluster.** Either let `make up` create a kind cluster, or connect kubectl to an existing one. For anything other than kind or minikube, push `devon-demo:1.0.0`, `devon-demo:1.1.0` and `redis:7.2.0` to a registry the nodes can pull from.
- [ ] **Chaos context.** If the cluster's kubectl context isn't `kind-devon`, set `KUBE_CONTEXT` in `.env` so `devon-chaos` targets it.
- [ ] **Old clones.** If you ran Devon before the move to `rabatkalim`, nothing to do: the agent re-points its `.work/` clones on the next sync. Run `make kubeconfigs` if the agent's cluster tokens are older than 7 days.

## Quick start

Prerequisites: Docker, kubectl, helm, [uv](https://docs.astral.sh/uv/), and kind (or another cluster). About 6 GB free disk and 8 GB RAM.

```bash
cp .env.example .env        # fill in the TODO list above
./run.sh                    # deploys everything to the current kubectl context, then runs the agent
```

`run.sh` works on any cluster kubectl is connected to (kind, minikube, others). It installs Python deps and kubeconform, builds and loads the demo images, installs Prometheus/Alertmanager and ArgoCD, gives ArgoCD the repo credentials, applies the agent's identities and the demo app, port-forwards whatever isn't reachable on localhost, and starts the agent (scoreboard at http://localhost:8088). Re-running it is safe. `./run.sh --no-agent` deploys only.

No cluster yet? `make up` creates a kind cluster named `devon` with the ports mapped, then runs the same deployment; start the agent with `make agent`.

`make seed` is only for a brand-new gitops repo; `rabatkalim/devon-gitops` is already seeded.

In another terminal, break something:

```bash
make chaos-list
uv run devon-chaos inject oom-limit     # or: make barrage
make reset                              # back to baseline when done
```

With `PREMERGE=true`, propose a change instead of pushing it, and Devon checks the pull request before merge:

```bash
uv run devon-chaos propose memory-100   # repeats the oom-limit mistake with other numbers: red
uv run devon-chaos propose memory-256   # a sound limit: green
```

Approve the fix in Telegram, or on the scoreboard page if Telegram isn't configured.

### No API key yet?

A scripted, OpenAI-compatible stand-in LLM lets you run the whole loop offline. It recognises the chaos catalog's commits and proposes the reverse edit:

```bash
make fake-llm               # terminal 1
make agent-offline          # terminal 2
```

### Tests

```bash
make test                   # unit tests: detectors, gate, tool loop, state machine (no cluster)
make scenarios              # every catalog fault end to end (needs `make up` + a running agent)
```

## How it works

| Piece | Where | What it does |
|---|---|---|
| Detectors | `agent/ingest/detectors.py`, `agent/detect.py` | K8s API watch, Alertmanager webhook, log tail, synthetic prober (via the API server's service proxy), 5-minute sweep. Deterministic; no LLM. |
| Incident manager | `agent/manager.py`, `agent/store.py` | State machine in SQLite. One incident per workload; signals merge into it. |
| Evidence pack | `agent/evidence.py` | Gathers what an investigation almost always needs (pods, events, logs, recent commits + diffs, ArgoCD, metrics, runbook, manifests) without the model. |
| LLM | `agent/llm/` | One OpenAI-compatible client. A single call reads the evidence pack and returns triage + diagnosis + fix; tools are there for rare follow-ups. |
| Memory | `agent/memory.py` | Lessons from finished incidents and rules from the team, in SQLite. No model call. |
| Read-only tools | `agent/tools/readonly.py` | `k8s_get`, `k8s_events`, `k8s_logs`, `prom_query`, `git_log`, `git_show`, `read_manifest`, `argocd_status`, `runbook_search`. |
| Validation gate | `agent/gate/` | Field-level fix allowlist, kustomize render, kubeconform, server-side dry run, policies, blast radius. |
| Approvals | `agent/notify/` | Telegram bot (inline buttons, approver allowlist) or the scoreboard's web page. |
| Verifier | `agent/verify.py` | Waits for ArgoCD to sync the fix, then watches the workload; reverts the fix if the symptom persists. |

### Model calls per incident

| Step | Model calls |
|---|---|
| Triage (still failing after the debounce? echo of another incident?) | 0, deterministic |
| Evidence collection | 0, the agent runs the read-only tools itself |
| Diagnosis + fix | **1** (plus 1 per follow-up tool the model asks for, at most 3) |
| Fix fails the validation gate | +1 (FIXER corrects it) |
| Rejected in Telegram | +1 (re-run with the reason) |
| Trust mode is about to apply a simple fix by itself | +1: the blind second opinion |
| `MULTI_AGENT=true` and the incident is important | +2: a blind diagnostician and a skeptic (+1 per skeptic tool look-up, at most 2). If one objects: +1 investigation and the review again |
| Postmortem | 0, built from the incident record |
| Explain button | 1 per press |

A typical incident is **one call of about 4–5K tokens**; the scoreboard API reports `llm_calls` and `tokens` per incident.
| Chaos | `chaos/cli.py` | Faults as ordinary-looking commits, so "what changed?" is real. |

### Safety

- The agent uses two Kubernetes identities (`infra/rbac/agent.yaml`). `devon-agent` is read-only (no Secrets) and is the only one the LLM's tools use. `devon-gate` can write in the `demo` namespace, but is only ever used with `--dry-run=server`.
- The agent changes the cluster through a PR in the gitops repo; the only exception is the cluster actions described below, which are off by default. By default (`DEVON_MODE=notrust`) a human approves every PR. In Trust mode (`DEVON_MODE=trust`) Devon still opens the PR, then merges it itself only if the fix is **simple** and everything else holds (`agent/trust.py`, `agent/complexity.py`). Simple means Devon itself, not the model, classified the rendered change as one small Deployment (1 container, 1 to 3 replicas, no PVC, not Recreate), the edit is an image tag, an HTTP probe path or a memory increase that matches the Kubernetes signals, and Git confirms it is an exact rollback of the latest recent change to that one file. A cluster action is simple only when it deletes one unready pod whose siblings are healthy. Everything else holds as well: the gate passed (and the sandbox proved the fix when `SIMULATE=true`), the blast radius is one object and deletes nothing, risk is low, **both** the diagnosis confidence and the separate fix confidence are at least `TRUST_MIN_CONFIDENCE`, no human rejected an earlier fix for the incident, and fewer than `TRUST_MAX_AUTO_PER_HOUR` fixes were applied automatically in the last hour. Last, a [blind second opinion](#research-basis) must name the same cause and type of fix. The merge is pinned to the PR head that was reviewed. Anything else goes to a human with the reason, and the PR and postmortem say when no human approved. Approvers can switch modes at runtime with `/trust` and `/notrust` in Telegram (`/mode` shows the current one) or the mode toggle on the scoreboard (`POST /api/mode`, needs `API_TOKEN` when set); the team chat is told of every switch, an open Trust incident falls back to a human the moment Trust is switched off, and a restart goes back to `DEVON_MODE`. Postmortems are committed directly, but only under `runbooks/`, which ArgoCD doesn't sync.
- With `ACTIONS_ENABLED=true` (off by default) Devon may also fix a problem that lives in runtime state and not in git, with one of three fixed actions: delete one stuck pod of the incident's workload, delete a failed Job, or delete evicted pods. Every action the model proposes is checked in plain code against a fresh snapshot (`agent/actions.py`): watched namespaces only, controller-owned pods only, never the last ready replica, never a PVC. Actions run as `devon-actor`, after approval in NoTrust mode, and are limited by `MAX_ACTIONS_PER_HOUR`. `devon-actor` (`infra/rbac/agent.yaml`) may only get, list and delete pods and Jobs in `demo`. To see one in action: `uv run devon-chaos inject wedge` wedges one api pod (its workers stop and `/ready` fails while `/healthz` keeps liveness green), and the fix is deleting that pod. `devon-chaos reset` clears a wedge Devon didn't.
- Every proposed change is diffed field by field against an allowlist (`agent/gate/allowlist.py`); anything else never reaches a human. An image may move to another tag, never to another registry or repository. Fix paths must be plain relative paths, a network kustomization may only list NetworkPolicy files the same fix creates, and on the rendered output a fix may only add or remove NetworkPolicies.
- The commit the model blames is checked in git, without a model call: it must be in the deployed history, be older than the problem and have changed this service's files. If not, the approval card, the PR and the scoreboard say so, and Trust mode never applies the fix.
- With `SIMULATE=true` (off by default) each fix is first tried in two throwaway namespaces, the current manifests and the fixed ones side by side (`agent/simulate.py`): the problem must reproduce and the fix must remove it, or the result goes back to the model. This runs as `devon-sim`, which a built-in ValidatingAdmissionPolicy (`infra/rbac/sim.yaml`) confines to `devon-sim-*` namespaces; the agent refuses to simulate if that policy isn't in force. In Trust mode a fix is applied automatically only if the sandbox proved it.
- With `PREMERGE=true` (off by default) Devon also tests every open pull request on the gitops repo in that sandbox, `main` next to `main` with the PR merged in (`agent/premerge.py`), and reports on the PR whether it would break a workload, naming a past incident with the same failure. It uses no model call and never merges, closes or edits a developer's PR. A PR runs before review, so forks, web addresses and unusual fields in a kustomization, images from a repository `main` doesn't use and pods with node access are refused. It warns; blocking the merge needs branch protection that requires the `devon/pre-merge` status. `GITHUB_TOKEN` needs *Commit statuses* write for the status; without it Devon only comments.
- In the cluster (`./run.sh --in-cluster`, Helm chart `deploy/devon`) there is one Devon per namespace, each with Roles in its own namespace only (and read access to its own ArgoCD Application): no ClusterRole, no Secrets.
- `API_TOKEN` protects approve, reject and clear on the scoreboard, and `WEBHOOK_TOKEN` protects the alert webhook. Both are empty by default (fine on a laptop; the agent warns); set them before the page is reachable from other machines.
- Logs and events are passed to the model as data, and the model's tools cannot write.

## Extra agents for important incidents

With `MULTI_AGENT=true` (off by default) two more agents check the investigator's answer before a person sees it (`agent/review.py`):

| Agent | Sees | Job |
|---|---|---|
| Investigator | evidence, memory, team rules | diagnosis and fix, as always |
| Blind diagnostician (`MODEL_FAST`) | evidence only | its own diagnosis; plain code compares the two |
| Skeptic (`MODEL_SMART`, read-only tools) | evidence and the proposal | find what proves the proposal wrong, with a quote |

- **When.** The fix isn't simple, an earlier answer was sent back, a similar problem had a fix that failed, or Devon wants to hand over or ignore the incident. A simple first-try fix gets no extra calls. Not covered: an incident dropped as a symptom of another open one.
- **The judge is plain code.** If a reviewer objects, Devon investigates once more with the objection. If they still don't agree, a person decides and sees every view on the Why tab. An incident Devon wanted to ignore goes to an engineer instead.
- **An objection needs evidence.** Code checks that the skeptic's quote really is in the evidence, a tool result or the diff. Without that it is shown but doesn't send Devon back.
- **They can only object.** Agreement skips no check and no approval, and models can be wrong together. In Trust mode a reviewed fix is applied only if both agree.
- **Cost.** On a free-tier key expect rate-limit waits. Compare `make eval` with it on and off before relying on it.

## Memory: learning from past incidents

- **Lessons.** Every resolved or escalated incident becomes a lesson, unless Devon itself failed (for example, the model was down): the cause, what fixed it, and what was refused (a human's rejection and reason, a failed check, a fix that didn't help). Before each investigation the model gets up to three similar ones, scored by workload, symptoms and files. The scoreboard and the approval card show which ("Remembered #5").
- **Team rules.** Rejecting a fix with a reason makes that reason a standing rule. Approvers can also add one with `/remember <rule>` and drop one with `/forget <n>` in Telegram; `/rules` lists them.
- **How sure the cause is.** Each lesson labels its cause: confirmed (the fix worked), unconfirmed (never tested) or disproved (its fix was applied and did not help). The model and the Why tab see the label, so an old wrong guess isn't read as a fact.
- **A hint, not a permission.** No check reads the memory: a fix that worked before goes through the same gate, levels and approvals.
- **The blind second opinion doesn't get it**, because past lessons are Devon's own earlier answers.
- **Postmortems** are still committed to `runbooks/postmortems/` for people. The model can search them, but they no longer push the team's runbook out of the evidence.

The memory lives in Devon's database (`DB_PATH`), so deleting that file erases it.

## Research basis

Trust mode's last check is inspired by a peer-reviewed study:

> Kumaran, D., Fleming, S. M., Markeeva, L., et al. **Competing Biases underlie Overconfidence and Underconfidence in LLMs.** *Nature Machine Intelligence* 8, 614–627 (2026). [doi:10.1038/s42256-026-01217-9](https://doi.org/10.1038/s42256-026-01217-9) ([2025 preprint](https://arxiv.org/abs/2507.03120))

**What it found.** A model that can see its own earlier answer becomes more confident in it and rarely changes its mind. In the preprint, models changed their answer 13.1% of the time when they could see it and 32.5% when it was hidden.

**Why it matters here.** Devon's model rates its confidence in the same reply as its diagnosis, so it grades an answer it can see. Trust mode relies on that score to act without a human.

**What Devon does.** Just before an automatic fix, a separate call (`MODEL_FAST`) diagnoses the same evidence pack and is told nothing about the first diagnosis, fix or score. Plain code compares the suspect commit and the type of fix, or the stuck pod for a cluster action (`agent/second_opinion.py`). If they differ, or the call fails, a human decides and the approval card says why. It can only stop an automatic fix, never allow one.

Whether it runs depends on the complexity level:

| Level | Second opinion | Decision |
|---|---|---|
| Simple | Yes, in Trust mode, once every other check has passed | Automatic only if both answers match |
| Moderate, Complex | No, a human reviews it anyway | Human approval |
| Unsupported: no safe fix, so no level is assigned (code bug, unknown cause) | No, there is no fix to apply | Escalated to an engineer |

**Limits.** The study used question answering, not Kubernetes incidents, and measured confidence from the model's internals rather than a number it writes. Our second call can also use a different model (`MODEL_FAST`, different from `MODEL_SMART` by default), which the study did not test. Two models can also agree and both be wrong, so the other safeguards still apply: the hourly limit, and for PR fixes the validation gate and automatic revert. Switch it off with `TRUST_SECOND_OPINION=false`.

## LLM setup

| | Hackathon | Closed network |
|---|---|---|
| Endpoint | Groq · `https://api.groq.com/openai/v1` | Ollama · `http://ollama:11434/v1` |
| Investigation + fixes | `openai/gpt-oss-20b` | `gpt-oss:20b` (~16 GB GPU) |
| Explanations, blind second opinion | `qwen/qwen3.8-27b` | `gpt-oss:20b` (same model is fine locally) |

Switch by changing `LLM_BASE_URL`, `LLM_API_KEY` and the model names in `.env`.

**Groq free tier:** limits are per model (8K tokens/minute and 1,000 requests/day each on our key), so the investigation and the blind second opinion use different models to get separate budgets. `LLM_REASONING_EFFORT=low` (sent to gpt-oss only) and trimming older tool output keep a whole incident around 10K tokens. Check `x-ratelimit-*` response headers or the Groq console for your org's current limits. A bigger model (`openai/gpt-oss-120b`) works too, but uses the same per-minute budget faster.

## Closed-network swaps

| Piece | Hackathon | Closed network |
|---|---|---|
| LLM | Groq | Ollama |
| Approvals | Telegram bot | Mattermost / Rocket.Chat bot, or the built-in web approval page (**to decide**; Telegram needs the internet) |
| Git server | GitHub (`agent/githost/github.py`) | Gitea / GitLab (same three methods) |
| Images, packages | public registries, PyPI | Harbor mirror, wheelhouse; kubeconform also needs a local schema mirror |

## Known limits

- **PVC filling up** is in the catalog but refuses to run on kind's default `local-path` storage: it has no quota, so it would fill the laptop's disk. It needs a CSI driver with volume stats (e.g. `csi-driver-host-path`).
- **Approvals from the scoreboard** need `API_TOKEN` only when it is set; it is empty by default.
- **ArgoCD polls git every 20 s**, so a merged fix takes up to ~30 s to apply.
- The kubeconfig tokens expire after 7 days; run `make kubeconfigs`. The agent warns a day ahead and `/api/health` shows the hours left.
- **Simulation** needs namespace create/delete (cluster-level), so the per-namespace Helm chart doesn't include it; use a laptop Devon for `SIMULATE=true`. PVC fixes are not simulated.
- The demo uses NodePorts 30000, 30090, 30093 and 30443. On a shared cluster, check they're free first.

## Design docs

| File | What's in it |
|---|---|
| [design/DESIGN.md](design/DESIGN.md) | **Start here.** The complete current design: every component, its interactions, the incident lifecycle, model use, the validation gate, identities and permissions, failure handling, interfaces, the demo platform and fault catalog. |
| [design/architecture.html](design/architecture.html) | Full design doc: demo story, architecture, detection layers, components, closed-network path, guardrails, fault catalog, decisions, work split, risks. |
| [design/diagrams.md](design/diagrams.md) | Earlier Mermaid diagrams from the planning stage (superseded by DESIGN.md). |
| [design/plan.md](design/plan.md) | The original planning outline. |
