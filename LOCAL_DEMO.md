# Devon, run locally: what actually happens

A real run of Devon on a laptop (macOS, Apple Silicon) on 2026-12-21, with the real outputs. Times are local (UTC+2). The example is the simplest fault in the catalog, `oom-limit`: someone lowers the `api` container's memory limit below what it uses, so Kubernetes kills it.

## The idea in one paragraph

Devon is an on-call engineer that never sleeps but isn't allowed to touch anything directly. It **watches** the cluster, and when something breaks it **asks "what changed?"** by reading the git history of the manifests. It **writes the fix as a pull request**, a **human presses Approve** in Telegram, **ArgoCD** rolls the merged fix out, and Devon **watches for 180 s** to make sure it worked. If it didn't, Devon reverts its own fix.

```
 you push a bad commit ──► ArgoCD applies it ──► pod crashes
                                                     │
   Devon:  detect ─► triage ─► investigate ─► validation gate ─► PR ─► Telegram card
                                                                          │ Approve
             close ◄─ verify 180 s ◄─ ArgoCD applies ◄─ merge PR ◄────────┘
             (postmortem)   └─ still broken? git revert + escalate
```

## What's running, and where

| Piece | Technology | Where it runs | How you reach it |
|---|---|---|---|
| Cluster | kind (Kubernetes in Docker) | Docker Desktop | `kubectl --context kind-devon` |
| Demo app: `frontend`, `api`, `redis` | Python stdlib app, Redis | namespace `demo` | http://localhost:8000 |
| Metrics + alerts | Prometheus, Alertmanager (kube-prometheus-stack, Helm) | namespace `monitoring` | http://localhost:9090, http://localhost:9093 |
| GitOps | ArgoCD, syncing `apps/` of `rabatkalim/devon-gitops` every 20 s | namespace `argocd` | https://localhost:8443 |
| Source of truth | GitHub repo `rabatkalim/devon-gitops` | github.com | PRs are Devon's only way to change the cluster |
| **Devon** | Python, FastAPI/Uvicorn, SQLite | your laptop, outside the cluster | scoreboard http://localhost:8088 |
| Brain | Groq, `openai/gpt-oss-120b` (diagnosis and fixes) / `openai/gpt-oss-20b` (the Explain button) | Groq cloud | `LLM_BASE_URL` in `.env` |
| Approvals | Telegram bot | the "Devops by Devon" group | Approve / Reject / Explain buttons |
| Validation | kustomize, kubeconform, `kubectl --dry-run=server`, built-in policies | your laptop | runs inside Devon |

Ports come from `.env` (`AGENT_PORT=8088`, `PROMETHEUS_URL`, `ALERTMANAGER_URL`) and `infra/kind.yaml` (host 8000/9090/9093/8443 → NodePorts 30000/30090/30093/30443).

In this run Devon used two Kubernetes identities: `devon-agent` is read-only (no Secrets), and `devon-gate` has write access in `demo` but is only ever used with `--dry-run=server`.

> This run was made before Trust mode and cluster actions were merged to `main`. It shows the default flow, where a human approves every fix. See the README for the newer options.

## How to run it

```bash
# once: tools (Docker Desktop must be running)
brew install kind helm kubeconform
cp .env.example .env               # GITHUB_TOKEN, LLM_API_KEY, Telegram bot (see README "TODO before the first run")

make up                            # kind cluster + Prometheus + ArgoCD + demo app   (~8 min the first time)
make agent                         # terminal 1: Devon
uv run devon-chaos inject oom-limit    # terminal 2: break something
# press Approve on the Telegram card
make down                          # delete the cluster when you're done
```

> **One Devon per gitops repo.** Every Devon that syncs `rabatkalim/devon-gitops` sees every fault pushed there, and they race to fix it (see [what went wrong](#what-went-wrong-in-this-run-and-what-it-teaches)). Agree with the team on who runs the demo when.

---

## The run, step by step

### 0. Healthy baseline

`make up` ends with:

```
==> agent identities + demo application
    wrote .work/devon-agent.kubeconfig
    wrote .work/devon-gate.kubeconfig
deployment "api" successfully rolled out
deployment "frontend" successfully rolled out

Ready on kind-devon.
  frontend      http://localhost:8000
  prometheus    http://localhost:9090
  alertmanager  http://localhost:9093
  argocd        https://localhost:8443  (admin / <from argocd-initial-admin-secret>)
  scoreboard    http://localhost:8088  (once the agent runs)
```

```
$ kubectl get pods -n demo
NAME                        READY   STATUS    RESTARTS   AGE
api-689b55585c-hxnnv        1/1     Running   0          22s
frontend-79fd68d646-qs4rp   1/1     Running   0          22s
redis-7d8b848c6-2ktl9       1/1     Running   0          22s

$ kubectl -n argocd get applications
NAME   SYNC STATUS   HEALTH STATUS
demo   Synced        Healthy

$ curl -s localhost:8000
<h1>devon demo</h1><p>hits: 2 (api 1.0.0)</p>
```

The frontend calls the `api`, which increments a counter in `redis`. All three are healthy.

Start Devon (`make agent`):

```
11:11:05 INFO devon.telegram: telegram bot polling; approvers=[<TELEGRAM_APPROVERS>]
11:11:05 INFO devon.detect: watching 7 streams
11:11:05 INFO devon: devon agent up: scoreboard http://localhost:8088  llm=https://api.groq.com/openai/v1 (openai/gpt-oss-20b / openai/gpt-oss-120b)  approvals=telegram
```

"7 streams" are the Kubernetes watches: pods, events, deployments, endpoint slices and PVCs in `demo`, plus nodes and the ArgoCD app. The log tail, the synthetic prober and the 5-minute sweep run alongside them.

### 1. Break it: a fault is just a normal-looking commit

```
$ uv run devon-chaos list
oom-limit            api       resources      limit below usage (~120Mi) -> restore 128Mi/512Mi
bad-image            api       image          tag does not exist -> back to 1.0.0
config-key           api       config         REDIS_URL missing -> restore key
...
$ uv run devon-chaos inject oom-limit          # 11:11:50
injected oom-limit            -> api: limit below usage (~120Mi) -> restore 128Mi/512Mi
```

What it pushed to `main` of the gitops repo, as "demo-dev", with an innocent message:

```diff
c69a999 demo-dev: api: tighten memory to free node capacity

           resources:
-            requests: { cpu: 50m, memory: 128Mi }
-            limits: { memory: 512Mi }
+            requests: { cpu: 50m, memory: 64Mi }
+            limits: { memory: 96Mi }
```

Devon is never told this is a fault. It has to work it out, exactly as it would with a real teammate's change.

### 2. ArgoCD applies it, and the pod dies (about 5 s later)

```
$ kubectl get pods -n demo                      # 11:11:59
NAME                        READY   STATUS             RESTARTS     AGE
api-689b55585c-hxnnv        1/1     Running            0            30m    <- old pod, kept until the new one is ready
api-7b5797cc4-8x6h5         0/1     CrashLoopBackOff   1 (4s ago)   5s     <- new pod with the 96Mi limit
frontend-79fd68d646-qs4rp   1/1     Running            0            30m
redis-7d8b848c6-2ktl9       1/1     Running            0            30m

$ kubectl -n demo describe pod -l app=api | grep -A4 "Last State"
    Last State:     Terminated
      Reason:       OOMKilled
      Exit Code:    137
```

The `api` allocates about 100 MB at startup (`BALLAST_MB=100`), so a 96Mi limit kills it every time.

### 3. Detect: no AI, just watching

```
11:11:54 INFO devon.manager: incident #1 opened: api: Unhealthy: Readiness probe failed: Get "http://10.244.0.25:8080/healthz": dial tcp 10.244.0.25:8080: connect: connection refused
```

The Kubernetes watch and the sweep caught it 4 s after the push. One incident is kept per workload, and later signals (OOMKilled, BackOff) are merged into it, stored in SQLite (`.work/devon.db`).

### 4. Triage: still broken after 30 s? (no AI)

```
11:12:25 INFO devon.manager: #1 -> TRIAGED still failing after 30s
```

Plain code. Blips that heal themselves get dropped here and never cost a model call. Later in the run a second incident, `ArgoCD app demo Degraded`, was opened and then dropped by this same check:

```
11:13:56 INFO devon.manager: incident #2 opened: ArgoCD app demo Degraded
11:14:26 INFO devon.manager: #2 -> DROPPED recovered by itself before triage
```

### 5. Investigate: collect evidence, then one model call

Devon first gathers the evidence itself with read-only tools, without using the model (the "evidence pack", 8,422 characters here):

| Tool | What it asked |
|---|---|
| `k8s_get` | pods with `app=api` |
| `k8s_events` | events of the crashing pod |
| `k8s_logs` | logs of the previous (crashed) container |
| `git_log` | the last 6 commits under `apps/` |
| `git_show` | the diffs of `c69a999` (the fault) and the commit before it |
| `argocd_status` | `sync=Synced revision=c69a9992 health=Progressing` |
| `prom_query` | peak memory of each container over the last hour |
| `runbook_search` | `CrashLoopBackOff OOMKilled ProbeFailing` |

Then **one** LLM call (4,834 tokens) returns the diagnosis and the fix together:

```json
{
  "severity": "critical",
  "root_cause": "The last GitOps commit (c69a999) reduced the API container memory request to 64Mi and limit to 96Mi, which is below the observed peak usage (~119Mi). This caused OOMKilled, leading to CrashLoopBackOff and readiness probe failures.",
  "suspect_commit": "c69a999",
  "fix_class": "resources",
  "confidence": 0.96,
  "evidence": [
    "Watch OOMKilled: container api was OOMKilled 1s ago",
    "Peak memory in last hour: 119476224 bytes (~114Mi)",
    "Commit c69a999 diff: requests 128Mi→64Mi, limits 512Mi→96Mi"
  ]
}
```

It found the exact commit, and it backed the claim with a real number from Prometheus.

### 6. Validation gate: is the fix safe to show a human? (no AI)

```
 ✅ allowlist  all changed fields are in allowed fix classes
 ✅ render     kustomize build ok
 ✅ schema     kubeconform: 11 resources found - Valid: 9, Invalid: 0, Errors: 0, Skipped: 2
 ✅ dry-run    configmap/api-config-42kcm67hf2 serverside-applied (server dry run)
 ✅ policy     built-in policies pass (kyverno CLI not installed)
 blast radius: rolling restart of Deployment/api (1 pod)
```

The allowlist compares every changed field with a fixed list (memory, image tag, probe path…). If the model tried to change anything else, the fix would never reach a human; Devon would go back to the model with the failure, at most twice.

```
11:12:39 INFO devon.manager: #1 -> FIX_PROPOSED api: restore memory resources to prevent OOMKilled
11:12:42 INFO devon.manager: #1 -> AWAITING_APPROVAL PR #3 opened
```

**52 seconds from the bad push to a ready-to-merge fix.**

### 7. The pull request

[rabatkalim/devon-gitops#3](https://github.com/rabatkalim/devon-gitops/pull/3), branch `devon/incident-1-1`:

```diff
           resources:
-            requests: { cpu: 50m, memory: 64Mi }
-            limits: { memory: 96Mi }
+            requests: { cpu: 50m, memory: 128Mi }
+            limits: { memory: 512Mi }
```

The PR body (shortened):

> **Root cause:** The last GitOps commit (c69a999) reduced the API container memory request to 64Mi and limit to 96Mi, which is below the observed peak usage (~119Mi)…
> **Fix:** Revert the memory request and limit to the previous safe values (128Mi request, 512Mi limit)… (risk: low)
> **Validation gate:** ✅ allowlist ✅ render ✅ schema ✅ dry-run ✅ policy
> **Blast radius:** rolling restart of Deployment/api (1 pod)
> Confidence: 0.96

### 8. A human approves (Telegram)

`@devon_maor_bot` posts the same summary plus the diff to "Devops by Devon", with three buttons: **✅ Approve · ❌ Reject · 💬 Explain**. Only the users in `TELEGRAM_APPROVERS` can press them. Reject asks for a reason, which goes back to the model for another attempt. Explain is one extra model call that describes the incident in plain words.

```
11:21:06 #1 -> APPLYING merging PR #3
```

### 9. Apply → verify → close

In this run **another Devon** (a teammate's, syncing the same repo) had already fixed the same fault about 7 minutes before the Approve press, so GitHub refused to merge PR #3 (`405 Pull Request has merge conflicts`), and Devon escalated rather than guess:

```
11:21:07 INFO devon.manager: #1 -> ESCALATED agent error: RuntimeError: GitHub PUT /pulls/3/merge: 405 {"message":"Pull Request has merge conflicts", ...}
```

The other Devon ran the same code through the remaining stages, and its postmortem (committed automatically to `runbooks/postmortems/`, which ArgoCD doesn't sync) shows them:

```
- 09:13:34 UTC  DETECTED: api: container api OOMKilled
- 09:14:05 UTC  TRIAGED: still failing after 30s
- 09:14:05 UTC  INVESTIGATING
- 09:14:12 UTC  FIX_PROPOSED: api: increase memory request to prevent OOMKilled
- 09:14:17 UTC  AWAITING_APPROVAL: PR #5 opened
- 09:14:27 UTC  APPLYING: merging PR #5
- 09:14:50 UTC  VERIFYING: ArgoCD synced 4c3867a4; watching for 180s
- 09:18:06 UTC  RESOLVED: rollout complete and no symptoms for 180s. Time to resolve: 271s
```

- **APPLYING:** Devon merges the PR (squash).
- **VERIFYING:** Devon waits until ArgoCD reports the merge commit as synced, then watches the workload for `VERIFY_WINDOW_S` (180 s).
- **RESOLVED:** no symptom for 180 s. A postmortem is written from the incident record, with no model call.
- If the symptom had come back, Devon would have reverted its own commit (**ROLLED_BACK**) and escalated to a person.

Back to healthy:

```
$ kubectl -n argocd get applications
NAME   SYNC STATUS   HEALTH STATUS
demo   Synced        Healthy

$ curl -s localhost:8000
<h1>devon demo</h1><p>hits: 69 (api 1.0.0)</p>
```

### Cost of the incident

| Step | Model calls |
|---|---|
| Detect, triage, evidence, gate, PR, verify, postmortem | 0 |
| Diagnosis + fix | **1** (4,834 tokens) |

---

## What went wrong in this run, and what it teaches

1. **Several Devons on one gitops repo fight each other.** Three agents were connected to `rabatkalim/devon-gitops`. All of them saw the fault and each opened a PR (#3, #4, #5). #4 restored the right values. #5, merged a minute later, raised the request further to 256Mi, although #4 had already fixed the problem. #3 (ours) then conflicted. `apps/` had to be put back to the seed by hand afterwards (`cea045d`). This is what HANDOFF feature **D** (one Devon per namespace) and a "who demos when" rule are for.
2. **The postmortem blamed the wrong commit.** The other Devon's postmortem names `ad81d46` (an earlier injection of the same fault) instead of `c69a999`. When the same fault appears twice in the history, the model can pick the older one.
3. **False incidents on agent start.** The first time the agent started, the sweep found boot-time `Readiness probe failed` events from pods that were healthy by then. Kubernetes keeps events for about an hour, so triage's "still failing?" check said yes. Two pointless investigations followed (about 37K tokens), and one proposed a needless probe change. Workaround: `kubectl -n demo delete events --field-selector type=Warning` before starting Devon. Real fix: in triage, ignore events older than the debounce window.
4. **One Telegram bot = one Devon.** Telegram allows only one program to read a bot's updates (`Conflict: terminated by other getUpdates request`). Each person running Devon needs their own bot (via @BotFather). Several bots can share a group.
5. **`make reset` can't work on this repo yet:** it needs a `baseline` git tag, which `rabatkalim/devon-gitops` doesn't have.

## macOS fixes made on this branch

- `run.sh` and the `Makefile` downloaded **kubeconform for Linux/amd64**, which can't run on a Mac, so the gate's schema check would always fail. They now pick the binary for the machine's OS and CPU.
- `run.sh` crashed at the very end on macOS's bash 3.2 (`PF_PIDS[@]: unbound variable` with `set -u` and an empty array). Fixed.
