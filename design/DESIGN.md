# Devon: complete design

This document covers every working part of Devon and how it talks to everything around it, as the code works today. GitHub renders the Mermaid diagrams inline.

| Repo | What's in it |
|---|---|
| [`rabatkalim/Devon`](https://github.com/rabatkalim/Devon) | The agent, the chaos harness, the scoreboard, the demo app and the platform scripts |
| [`rabatkalim/devon-gitops`](https://github.com/rabatkalim/devon-gitops) | The demo app's manifests (`apps/`) and the runbooks and postmortems (`runbooks/`). ArgoCD syncs `apps/` into the cluster. |

---

## 1. The whole system

```mermaid
flowchart LR
  subgraph cluster["kind cluster"]
    direction TB
    app["Demo app · ns demo<br/>frontend · api · redis"]
    k8s["Kubernetes API"]
    prom["Prometheus + Alertmanager<br/>ns monitoring"]
    argo["ArgoCD · ns argocd<br/>app 'demo', auto-sync"]
  end

  subgraph agent["Devon agent · Python process · :8088"]
    direction TB
    det["Detectors<br/>watch · sweep · log tail · prober"]
    hook["POST /alerts"]
    mgr["Incident manager<br/>state machine"]
    db[("SQLite<br/>.work/devon.db")]
    ev["Evidence pack"]
    tools["Read-only tools"]
    llmc["LLM client"]
    gate["Validation gate"]
    ver["Verifier"]
    pm["Postmortem writer"]
    web["Scoreboard + REST API"]
    note["Notifier<br/>Telegram or web"]
  end

  subgraph ext["Outside the cluster"]
    direction TB
    gitops[("devon-gitops repo<br/>GitHub")]
    llm["LLM endpoint<br/>OpenAI-compatible<br/>Groq · Ollama"]
    tg["Telegram chat"]
    human(["On-call engineer"])
    chaos["Chaos harness<br/>devon-chaos"]
  end

  prom -- "scrape /metrics" --> app
  prom -- "alert webhook" --> hook
  k8s -- "watch streams, lists, logs" --> det
  det -- "HTTP via service proxy" --> k8s
  det --> mgr
  hook --> mgr
  mgr <--> db
  mgr --> ev --> tools
  tools -. "read-only identity" .-> k8s
  tools -. PromQL .-> prom
  tools -. "git log / show / read" .-> gitops
  mgr --> llmc -- "1 call per incident" --> llm
  mgr --> gate
  gate -. "dry run, gate identity" .-> k8s
  mgr -- "push branch, open PR, merge, revert" --> gitops
  mgr --> note --> tg <--> human
  human -- "approve / reject on the page" --> web
  web --> mgr
  mgr --> ver
  ver -. "app status, rollout, alerts" .-> k8s
  ver -.-> prom
  mgr --> pm -- "commit runbooks/postmortems/" --> gitops
  chaos -- "fault as a normal commit" --> gitops
  gitops -- "poll every 20s" --> argo
  argo -- apply --> k8s
  k8s --> app
```

**The rule that shapes everything:** the agent never changes the cluster through the Kubernetes API. Every change is a commit to `devon-gitops`, and ArgoCD is the only thing that applies it. A fix becomes a commit only after a person approves it. Solid lines change something; dashed lines only read.

---

## 2. The parts

| Part | Code | What it does | Talks to |
|---|---|---|---|
| Entry point | `agent/main.py` | Builds every part from settings, starts the detectors, the web server and the notifier | everything below |
| Settings | `agent/config.py`, `.env` | All endpoints, models, tokens, timings and limits | read by every part |
| Detectors | `agent/ingest/detectors.py`, `agent/detect.py` | Plain code, no model. Turn cluster state into `Signal`s | Kubernetes API |
| Alert webhook | `agent/server.py` `POST /alerts` | Turns Alertmanager alerts into `Signal`s and tracks the Watchdog heartbeat | Alertmanager |
| Incident manager | `agent/manager.py` | Groups signals into incidents and drives each one through the state machine | all agent parts |
| Store | `agent/store.py` | SQLite: incidents, transitions, signals, steps, token use | manager, verifier, web |
| Evidence pack | `agent/evidence.py` | Gathers the facts almost every investigation needs, without the model | read-only tools |
| Extra agents | `agent/review.py` | `MULTI_AGENT=true` only: a blind diagnostician and a skeptic check the answer on important incidents; plain code judges. They can object, never approve | LLM client, read-only tools |
| Memory | `agent/memory.py` | Lessons from finished incidents and team rules, added to each investigation as a hint; never read by a check or the blind second opinion | SQLite |
| Read-only tools | `agent/tools/readonly.py`, `registry.py` | `k8s_get`, `k8s_events`, `k8s_logs`, `prom_query`, `git_log`, `git_show`, `read_manifest`, `argocd_status`, `runbook_search` | Kubernetes API, Prometheus, gitops clone |
| LLM client | `agent/llm/client.py`, `prompts.py` | OpenAI-compatible calls with JSON output, tool calls, rate-limit backoff and another try when the model writes invalid JSON | LLM endpoint |
| Validation gate | `agent/gate/validate.py`, `allowlist.py`, `infra/policies/` | Seven checks every fix must pass before a person sees it (the seventh, the sandbox, only with `SIMULATE=true`) | Kubernetes API (dry run only), kustomize, kubeconform, kyverno |
| Pre-merge check | `agent/premerge.py` | With `PREMERGE=true`, runs each open developer PR next to `main` in the sandbox (as `devon-sim`), reports on the PR whether it would break a workload and names a matching past incident. No model call; never merges or edits a PR | sandbox, `devon-gitops`, GitHub |
| Git clone | `agent/gitrepo.py` | The agent's local clone of `devon-gitops` (`.work/agent-gitops`): read, branch, commit, revert, push | `devon-gitops` |
| Git host | `agent/githost/github.py` | Opens, merges and closes PRs through the GitHub REST API | GitHub |
| Notifier | `agent/notify/telegram.py`, `base.py` | Progress updates and the approval card. Approve / Reject / Explain buttons; only listed approvers count | Telegram, or the console when Telegram isn't configured |
| Verifier | `agent/verify.py` | Waits for ArgoCD to sync the fix, then watches the workload | Kubernetes API, Alertmanager |
| Postmortem writer | `agent/manager.py` `postmortem_markdown` | Builds the postmortem from the incident record (no model call) and commits it | `devon-gitops` |
| Scoreboard + API | `scoreboard/index.html`, `agent/server.py` | One incident at a time (fix, why, evidence) with web approvals; an overview per period; questions about past incidents. With several Devons, a list to choose one from (`scoreboard/fleet.html`) | browser |
| Chaos harness | `chaos/cli.py` | Injects faults as ordinary-looking commits; `reset` returns to the baseline | `devon-gitops`, ArgoCD refresh |
| Demo app | `demo-app/app.py` | One image, two roles (api, frontend), plus redis | runs in the cluster |
| Platform | `run.sh`, `infra/bootstrap.sh`, `infra/rbac/agent.yaml`, `infra/argocd/app.yaml` | kind, Prometheus stack, ArgoCD and its repo credentials, the agent's two identities | cluster |

---

## 3. Detection

```mermaid
flowchart LR
  subgraph sources["Deterministic detectors · no model"]
    w["K8s watch<br/>pods · events · deployments<br/>endpointslices · nodes · PVCs · ArgoCD app"]
    s["Sweep<br/>full scan every 5 min"]
    l["Log tail<br/>error lines every 15s"]
    p["Synthetic prober<br/>every 15s, 3 fails = signal"]
    a["Alertmanager webhook<br/>DemoHighErrorRate · DemoMemoryNearLimit<br/>+ built-in rules"]
  end
  sig["Signal<br/>source · namespace · workload<br/>symptom · severity · evidence"]
  w --> sig
  s --> sig
  l --> sig
  p --> sig
  a --> sig
  sig --> key{"key = namespace/workload"}
  key -- "incident already open" --> attach["Attach as evidence<br/>raise severity if higher"]
  key -- "escalated, still signalling" --> attach2["Attach to the escalated incident"]
  key -- "downstream of an open incident" --> attach3["Keep it with the dropped duplicate<br/>no new incident"]
  key -- "new" --> open["Open incident<br/>start its pipeline"]
```

- **One incident per workload.** Forty crashing pods are one incident, and a crash loop, a failing probe and a 5xx alert on `api` all merge into it as evidence. The same signal is recorded at most once a minute.
- **Probes** go through the API server's service proxy: `frontend /`, `api /healthz` and `api /deps`, the path that catches a NetworkPolicy blocking api → redis while every pod looks healthy.
- **Health of the detectors themselves** is on `GET /api/health`: the last run of each detector, and the age of Alertmanager's Watchdog heartbeat.

---

## 4. Incident lifecycle

```mermaid
stateDiagram-v2
  direction LR
  [*] --> DETECTED
  DETECTED --> DROPPED: recovered within the 30s debounce
  DETECTED --> TRIAGED: still failing (deterministic check)
  TRIAGED --> DROPPED: echo of another incident
  TRIAGED --> INVESTIGATING
  INVESTIGATING --> DROPPED: not actionable, or downstream of another incident
  INVESTIGATING --> ESCALATED: low confidence, no safe fix, or PR rate limit
  INVESTIGATING --> FIX_PROPOSED: the gate passes
  INVESTIGATING --> INVESTIGATING: the gate fails, retry with the failures
  FIX_PROPOSED --> AWAITING_APPROVAL: PR opened, card sent
  FIX_PROPOSED --> APPLYING: Trust mode, the fix qualifies
  FIX_PROPOSED --> INVESTIGATING: the extra agents object, or the action's target changed
  FIX_PROPOSED --> ESCALATED: cluster action limit reached
  AWAITING_APPROVAL --> INVESTIGATING: rejected, retry with the reason
  AWAITING_APPROVAL --> ESCALATED: no decision in 30 min
  AWAITING_APPROVAL --> APPLYING: approved, the agent merges the PR
  APPLYING --> ESCALATED: ArgoCD didn't sync
  APPLYING --> VERIFYING: ArgoCD synced the merge commit
  VERIFYING --> RESOLVED: rollout done and quiet for 180s
  VERIFYING --> ROLLED_BACK: symptom persists
  VERIFYING --> ESCALATED: a cluster action didn't help (nothing to revert)
  ROLLED_BACK --> ESCALATED: revert pushed, a person takes over
  RESOLVED --> [*]
  ESCALATED --> [*]
  DROPPED --> [*]
```

Every transition is a row in SQLite, with a timestamp and a note, which gives the scoreboard its timings and the postmortem its timeline. Not drawn: from any open state, a failure of Devon itself (model down, agent error) goes to `ESCALATED`, and a restart closes the incident as `DROPPED`. `tests/test_architecture.py` checks the manager against this diagram. Retries are capped by `MAX_FIX_ATTEMPTS` (default 2). After a restart, incidents that were still open are closed as `DROPPED`; any that are still failing are detected again.

---

## 5. One incident, end to end

The `oom-limit` fault: memory request and limit on `api` cut from 128Mi / 512Mi to 64Mi / 96Mi.

```mermaid
sequenceDiagram
  autonumber
  participant C as Chaos harness
  participant G as devon-gitops (GitHub)
  participant A as ArgoCD
  participant K as Kubernetes API
  participant D as Devon agent
  participant L as LLM endpoint
  participant T as Telegram
  participant E as Engineer

  C->>G: commit "api: tighten memory to free node capacity"
  A->>G: poll (every 20s)
  A->>K: apply Deployment
  K-->>D: watch: OOMKilled, CrashLoopBackOff
  D->>D: open incident, wait 30s, still failing?
  D->>T: "investigating…"
  D->>G: git fetch, reset to origin/main
  D->>K: evidence pack: pods, events, previous logs
  D->>G: evidence pack: recent commits and their diffs, manifests
  D->>K: evidence pack: ArgoCD status, peak memory (PromQL), runbook
  D->>L: ONE call: pack → triage + diagnosis + fix (JSON)
  L-->>D: root cause, suspect commit, confidence, new file contents
  D->>D: gate: allowlist, render, schema, dry run, policy, blast radius
  D->>G: push branch devon/incident-N-1, open PR
  D->>T: card: cause, evidence, diff, checks, blast radius + buttons
  E->>T: Approve (must be in TELEGRAM_APPROVERS)
  T-->>D: button callback
  D->>G: merge PR
  A->>G: poll
  A->>K: apply the fix
  D->>K: ArgoCD revision = merge sha and Synced?
  D->>K: rollout complete, then 180s with no symptoms
  D->>T: resolved, with time to resolve
  D->>G: commit runbooks/postmortems/…md
```

If the symptom is still there after the fix (2 bad checks in a row), the agent pushes a `git revert` of the merge commit to `main` and escalates.

---

## 6. Model use

| Step | Model calls |
|---|---|
| Triage: still failing after the debounce? echo of another incident? | 0, plain code |
| Evidence collection | 0, the agent runs the read-only tools itself |
| Diagnosis + fix | **1**, plus 1 per follow-up tool call the model asks for (at most `MAX_TOOL_CALLS`, default 3) |
| The fix fails the gate | +1: the `FIXER` prompt corrects it |
| Rejected by a person | +1: a new investigation that includes the reason |
| Trust mode is about to apply a simple fix by itself | +1: the blind second opinion |
| `MULTI_AGENT=true`, important incidents only | +2 (blind diagnostician, skeptic), +1 per skeptic tool look-up (at most 2); after an objection +1 investigation and the review again |
| Postmortem | 0, built from the incident record |
| Explain button | 1 per press |

The model only ever sees text and asks for tool calls; the agent runs them, and every tool is read-only. Logs and events go to the model as data inside the evidence pack. Each incident records its `llm_calls` and `tokens` (shown on the scoreboard).

| | Hackathon | Closed network |
|---|---|---|
| Endpoint | Groq, `https://api.groq.com/openai/v1` | Ollama, `http://ollama:11434/v1` |
| Models | `openai/gpt-oss-20b` (investigation), `qwen/qwen3.8-27b` (explanations, blind second opinion) | `gpt-oss:20b` for both |

Switching is `LLM_BASE_URL`, `LLM_API_KEY` and the model names in `.env`.

---

## 7. The validation gate

Every proposed fix runs these checks in order. Any failure means no PR; the failures go back to the model for one more try.

| # | Check | How |
|---|---|---|
| 1 | Allowlist | Field-by-field diff of old vs new manifests (`agent/gate/allowlist.py`). Allowed: Deployment/StatefulSet replicas, container `resources`, `image` (tag only, same registry and repository), `env`/`envFrom`, probes (never a new `exec` command); Service `selector`, `targetPort`; ConfigMap `data`; NetworkPolicy (also create or delete); PVC storage request (at most double); Kustomization `resources`. Anything else is rejected, and so is a file that defines the same object twice. |
| 2 | Render | `kubectl kustomize apps/` builds the whole app |
| 3 | Schema | `kubeconform` (if installed in `.work/bin`) |
| 4 | Dry run | `kubectl apply --server-side --dry-run=server` with the `devon-gate` identity |
| 5 | Policy | `kyverno` CLI with `infra/policies/` (no `latest` tags, no privileged pods, memory limits required), or built-in equivalents |
| 6 | Blast radius | Which objects change and which pods will restart; shown on the approval card |
| 7 | Simulation | `SIMULATE=true` only (`agent/simulate.py`): the current and the fixed manifests run side by side in `devon-sim-<incident>-<n>-main` / `-fix`. **reproduced** = the workload breaks in `-main`; **fixed** = it rolls out in `-fix` and stays clean for `SIM_HEALTHY_S`. Not reproduced goes back to the investigation (the diagnosis is in doubt); reproduced but not fixed goes back to FIXER. PVC fixes are "not simulated". Off: shown as skipped |

Fix paths must be plain relative paths (no `..`), checked before anything is written. A kustomization in `apps/network/` may only add local files that the same fix creates, and on the rendered output a fix may only create or delete NetworkPolicies (plus a generator-renamed ConfigMap).

Extra limits outside the gate: confidence below `MIN_CONFIDENCE` (0.7) escalates instead of proposing a fix, and the agent opens at most `MAX_PRS_PER_HOUR` (5) PRs.

**Extra agents (`MULTI_AGENT=true`, important incidents only).** `agent/review.py` runs after the gate and before the PR, and before Devon escalates or ignores an incident. Important: the fix isn't simple, an earlier answer was sent back, a recalled incident had a fix that failed, or Devon is about to give up on the incident. An objection buys one extra investigation per incident, on top of `MAX_FIX_ATTEMPTS`; after that a person decides. The review replaces the Trust-mode second opinion for that incident and is at least as strict: both reviewers must agree. A failed or timed-out reviewer counts as "not confirmed". See the [README](../README.md#extra-agents-for-important-incidents).

**Commit check (every incident, no model call).** `GitRepo.check_suspect` looks up the commit the model blames: it must be in the deployed history, be older than the problem and have changed this service's files. A failed or impossible check doesn't stop the fix; it is shown on the approval card, the PR and the scoreboard, and Trust mode never applies that fix. A real cause in another service's files fails the check too unless the evidence pack included them, so a person decides.

**Blind second opinion (Trust mode, simple fixes only).** When every other Trust check has passed, `agent/second_opinion.py` sends the same evidence pack to `MODEL_FAST` in a fresh call that is told nothing about the first diagnosis. Plain code then requires the same suspect commit and fix class (or, for a cluster action, the same stuck pod, no suspect commit and no manifest fix). After the call Devon checks again: Trust is still on, the hourly limit isn't reached, and neither this workload's manifests (or a kustomization) nor the target pod changed meanwhile. The research behind it, and its limits, are in the [README](../README.md#research-basis).

---

## 8. Identities and permissions

```mermaid
flowchart TB
  subgraph k8s["Kubernetes"]
    ra["devon-agent<br/>ClusterRole devon-agent-read<br/>get/list/watch, no Secrets<br/>+ services/proxy get for probes"]
    rg["devon-gate<br/>read, + create/update/patch in ns demo<br/>used only with --dry-run=server"]
    rx["devon-actor<br/>delete pods and Jobs in ns demo<br/>only with ACTIONS_ENABLED=true"]
    rs["devon-sim<br/>write only inside devon-sim-* namespaces<br/>only with SIMULATE or PREMERGE"]
  end
  subgraph git["GitHub"]
    tok["GITHUB_TOKEN<br/>contents + pull requests write<br/>on rabatkalim/devon-gitops"]
    argoc["ArgoCD repo secret devon-gitops-repo<br/>same token, read"]
  end
  subgraph chat["Telegram"]
    appr["TELEGRAM_APPROVERS<br/>user IDs or @usernames"]
  end
  tools["Detectors, tools, verifier"] --> ra
  gate["Validation gate"] --> rg
  act["Cluster actions"] --> rx
  sbx["Sandbox, pre-merge check"] --> rs
  mgr["Incident manager"] --> tok
  argocd["ArgoCD"] --> argoc
  person["Engineer"] --> appr
```

| Who | Can | Can't |
|---|---|---|
| The model | Ask for read-only tool calls; propose file contents | Run anything itself, write anywhere, read Secrets |
| `devon-agent` (Kubernetes) | Read pods, logs, events, workloads, network policies, ArgoCD apps, monitoring objects; call services through the proxy | Write anything; read Secrets |
| `devon-gate` (Kubernetes) | Server-side dry runs in `demo` | Is never used without `--dry-run=server` |
| The agent (GitHub token) | Push `devon/incident-*` branches, open/merge/close PRs, push reverts of its own merges and postmortems under `runbooks/` to `main` | Merge without an approval in Telegram or on the web page, except in Trust mode for a fix Devon classifies as simple (an exact, Git-confirmed rollback of one small Deployment, both confidence scores ≥ `TRUST_MIN_CONFIDENCE`, and a matching blind second opinion unless switched off; see `agent/complexity.py`) |
| ArgoCD | Read `devon-gitops`, apply `apps/` to `demo` (prune + self-heal) | Sync `runbooks/` (outside its path) |
| Approvers | Approve, reject with a reason, ask for an explanation | Approve under the name `devon (trust)`: it marks automatic fixes. When `TELEGRAM_APPROVERS` is empty, anyone in the chat can approve |
| `devon-actor` (Kubernetes) | Delete pods and Jobs in the watched namespace, for the fixed cluster actions in `agent/actions.py` | Delete PVCs or anything else; it is off unless `ACTIONS_ENABLED=true` |
| `devon-sim` (Kubernetes) | Create and delete `devon-sim-*` namespaces labelled `devon.dev/sim=true` and write workloads inside them | Write anywhere else: a ValidatingAdmissionPolicy (`infra/rbac/sim.yaml`, `failurePolicy: Fail`) denies it, and the agent checks with a dry run before each simulation that it does |

**In the cluster, one Devon per namespace** (`deploy/devon`, `./run.sh --in-cluster`): each release in `devon-system` gets `devon-<ns>-agent`, `-gate` and optionally `-actor` service accounts with **Roles in its own namespace only**, plus get/list/watch on its own ArgoCD Application (`resourceNames`). No ClusterRole. With `NAMESPACE_SCOPED=true` the agent doesn't watch nodes, ignores node alerts, and its model tools refuse other namespaces. Prometheus has no RBAC, so `prom_query` only runs a query in which every metric carries `namespace="<its namespace>"`. Alertmanager routes each namespace's alerts to its Devon; `/fleet` shows all of them.

The scoreboard's write endpoints need `API_TOKEN` and the alert webhook needs `WEBHOOK_TOKEN`, when set. Both are empty by default; set them before the page is reachable from other machines.

---

## 9. Failure handling

| When | Devon |
|---|---|
| The problem clears within 30s | Drops the incident without a model call |
| A symptom is downstream of another incident | Attaches it to the root incident; no second investigation |
| Low confidence, an unknown fault, or a code bug | Escalates with the evidence; no PR (the `app-bug` fault tests this) |
| The fix fails the gate | Sends the failures back for a corrected fix, up to 2 attempts |
| A person rejects the fix | Closes the PR with their reason and investigates again with it |
| Nobody decides within 30 min | Escalates |
| ArgoCD doesn't sync, or the sync fails | Escalates with ArgoCD's status |
| The fix didn't help | Pushes a revert of its merge commit, then escalates |
| The LLM is unreachable or rate-limited | Backs off on `retry-after`; if it still fails, escalates "LLM unavailable" |
| The agent crashes mid-incident | Records the error and escalates; on restart, open incidents are dropped and re-detected |
| The agent itself goes silent | Watchdog heartbeat age on `/api/health` and the scoreboard; each watch stream has its own heartbeat and a client-side timeout |
| The LLM or the agent fails an incident | Escalates, but marks it as Devon's failure: the same problem is investigated again after 2 min instead of staying muted |
| An incident is escalated or dropped with a PR still open | Closes the PR, so nobody merges an unapproved, unverified fix by hand |
| A revert conflicts | Reports the failure and leaves the gitops clone usable (abort + reset) |
| Another commit lands before ArgoCD syncs the fix | Counts the sync if the synced revision contains the fix |
| `main` moved and the fix PR (branched from the investigated revision) no longer merges | The merge fails, Devon closes the PR and escalates as its own failure, so the problem is investigated again on the new `main` after 2 min |
| The model gives no usable confidence score | Escalates with the model's root cause in the note; a fix without a fix confidence is never applied automatically |
| The blind second opinion disagrees, fails or takes over 2 min | Asks a human; the approval card says why |
| A kubeconfig token is about to expire | Warns at startup; `/api/health` shows the hours left |
| The sandbox can't prove a fix | Never asks anyone to approve it; escalates after the attempts run out |

---

## 10. Interfaces

**HTTP (agent, port 8088)**

| Method | Path | Used by |
|---|---|---|
| `POST` | `/alerts` | Alertmanager webhook |
| `GET` | `/` | Scoreboard page |
| `GET` | `/api/incidents` | Scoreboard: incidents + stats (open, resolved, escalated, MTTR, tokens) |
| `POST` | `/api/ask` | Ask page: answers a question from the last 30 days of incidents (one fast-model call, no tools). The model picks the chart, code counts the numbers |
| `GET` | `/` | The list of Devons when `FLEET_PEERS` is set (also at `/fleet`), otherwise this Devon's board |
| `GET` | `/board`, `/d/<key>/` | This Devon's board; the board of another Devon in `FLEET_PEERS`. `<key>` comes from its URL, e.g. `devon-shop` |
| `GET`, `POST` | `/d/<key>/api/...` | Passes the board's own calls (a fixed list, `PEER_PATHS`) to that Devon, because its address is inside the cluster. The other Devon checks its own `API_TOKEN` |
| `GET` | `/api/premerge` | Latest pre-merge result of each developer pull request |
| `GET` | `/api/overview?hours=24` | Overview page: problems that started in the period, by outcome and cause, with median fix and approval times, the period before it, and what needs a person now |
| `GET` | `/api/incidents/{id}` | Detail: diagnosis, fix, gate, signals, steps |
| `POST` | `/api/incidents/{id}/approve` · `/reject` · `/explain` | Web approvals |
| `GET` | `/api/health` | Detector heartbeats, Watchdog, LLM and notifier config |

**Telegram:** progress messages per incident; an approval card with ✅ Approve, ❌ Reject (asks for a reason as a reply) and 💬 Explain.

**Git (`devon-gitops`)**

| Path or branch | Written by |
|---|---|
| `apps/**` on `main` | People, the chaos harness, merged fix PRs, the agent's reverts |
| `devon/incident-<id>-<attempt>` branches | The agent, one per fix attempt |
| `runbooks/*.md` | People; the agent reads them through `runbook_search` |
| `runbooks/postmortems/*.md` | The agent, after each resolved incident |

---

## 11. The demo platform

```mermaid
flowchart LR
  subgraph demo["ns demo · synced from apps/"]
    fe["frontend<br/>GET / → api /items"] --> api["api<br/>/healthz · /deps · /items · /metrics"] --> redis[("redis 7.2.0<br/>+ PVC")]
  end
  pm["PodMonitor + PrometheusRule<br/>apps/monitoring/"] -.-> api
  net["apps/network/<br/>NetworkPolicies, empty at baseline"] -.-> redis
```

`./run.sh` deploys everything onto the cluster of the current kubectl context (kind, minikube or any other), and `make up` first creates the kind cluster `devon` with host port mappings, then calls it. It builds `devon-demo:1.0.0` and the buggy `1.1.0`, installs kube-prometheus-stack (Alertmanager posts to the agent), installs ArgoCD (polling every 20s) and its repo credentials, applies the agent's two identities and the `demo` Application, and writes `.work/devon-agent.kubeconfig` and `.work/devon-gate.kubeconfig` (tokens last 7 days; `make kubeconfigs` renews them). Where the ports aren't mapped, it port-forwards Prometheus (9090), Alertmanager (9093), the frontend (8000) and ArgoCD (8443) to localhost, then starts the agent.

**Fault catalog** (`uv run devon-chaos list`), each committed with an innocent-looking message:

| Fault | Change | Expected outcome |
|---|---|---|
| `oom-limit` | api memory 128Mi/512Mi → 64Mi/96Mi | restore the limits (`resources`) |
| `bad-image` | api image → `1.0.10` (doesn't exist) | back to `1.0.0` (`image`) |
| `config-key` | `REDIS_URL` renamed to `REDIS_URI` | restore the key (`config`) |
| `broken-probe` | liveness path `/healthz` → `/health` | restore the path (`probe`) |
| `selector` | Service selector → `app: api-v2` | back to `app: api` (`selector`) |
| `netpol` | NetworkPolicy blocks api → redis | allow `app: api` (`networkpolicy`) |
| `unschedulable` | api CPU request → 64 cores | restore 50m (`resources`) |
| `app-bug` | release `1.1.0` with a code bug | **escalate**, suggest a rollback |
| `frontend-bad-image` | frontend image → `1.0.1` | back to `1.0.0` (`image`) |
| `redis-bad-image` | redis image → `7.2.00` | back to `7.2.0` (`image`) |
| `pvc-fill` | fill redis's volume | grow the PVC (`pvc_size`); needs a CSI driver with volume stats |

`make barrage` injects `oom-limit`, `frontend-bad-image` and `redis-bad-image` at once; `make reset` returns `apps/` to the baseline.

---

## 12. Closed-network swaps

| Piece | Hackathon | Closed network |
|---|---|---|
| LLM | Groq | Ollama (`LLM_BASE_URL`) |
| Git host | GitHub (`agent/githost/github.py`) | Gitea or GitLab: the same three methods (`open_pr`, `merge_pr`, `close_pr`) |
| Approvals | Telegram | Mattermost / Rocket.Chat bot, or the built-in web page (behind auth) |
| Images, packages | Public registries, PyPI | Harbor mirror, a wheelhouse; kubeconform needs a local schema mirror |
