"""The architecture's promises, checked across modules (audit of 2026-12-21).

Each test pins one sentence of CLAUDE.md "Safety rules of the product" or of design/DESIGN.md:
what the model can reach, what each identity may do, which states an incident can move between,
and who may approve. Module-level behaviour is tested next to each module."""

import re
from pathlib import Path

import pytest
import yaml

from agent import actions, review
from agent.gate.validate import Gate
from agent.llm import prompts
from agent.llm.client import UNTRUSTED_NOTE
from agent.store import STATES, TERMINAL
from agent.tools import readonly
from agent.trust import AUTO_APPROVER
from tests.test_action_path import asked_again, setup  # noqa: F401  (setup is a fixture)
from tests.test_manager import DIAG, FakeGate, FakeLLM, FakeVerifier, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_review import ModerateGate
from tests.test_trust import BlastGate

ROOT = Path(__file__).resolve().parent.parent
DESIGN = (ROOT / "design/DESIGN.md").read_text()
END = {"RESOLVED", "ESCALATED", "DROPPED"}
TOOLS = {"k8s_get", "k8s_events", "k8s_logs", "prom_query", "git_log", "git_show", "read_manifest", "argocd_status",
         "runbook_search"}


# --- the model's tools are read-only ---------------------------------------------------------------

class Repo:
    """What the tools may do with the gitops clone: read. Any other attribute is an AttributeError."""
    async def sync(self): return "sha"
    async def log(self, path="", n=10): return "abc1234 2026-01-01T00:00:00+00:00 dana\n    msg"
    async def show(self, sha): return "diff"
    def read(self, path): return "text"
    def list_files(self, sub): return ["runbooks/oom.md"]


@pytest.fixture
def registry(monkeypatch):
    calls = []

    async def kubectl(kubeconfig, *args, **kw):
        calls.append((str(kubeconfig), args, kw))
        return 0, "{}"
    monkeypatch.setattr(readonly, "kubectl", kubectl)
    return readonly.build_tools("read.kubeconfig", Repo(), "http://prom", "apps", "argocd", "demo", "demo"), calls


def test_the_model_gets_exactly_the_documented_tools(registry):
    reg, _ = registry
    assert set(reg.tools) == TOOLS  # a new tool is a design decision: add it here and to DESIGN.md section 2
    row = next(line for line in DESIGN.splitlines() if line.startswith("| Read-only tools |"))
    assert all(f"`{name}`" in row for name in TOOLS)


async def test_every_cluster_call_a_tool_makes_is_a_read_with_the_read_identity(registry):
    reg, calls = registry
    for kind in readonly.KINDS:
        await reg.call("k8s_get", {"kind": kind})
        await reg.call("k8s_get", {"kind": kind, "name": "x", "namespace": "kube-system", "label_selector": "app=x"})
    await reg.call("k8s_events", {"namespace": "demo", "object_name": "api-1"})
    await reg.call("k8s_logs", {"pod": "api-1", "previous": True, "tail": 10**9, "container": "api"})
    await reg.call("argocd_status", {})
    assert len(calls) == 2 * len(readonly.KINDS) + 3
    for kubeconfig, args, kw in calls:
        assert kubeconfig == "read.kubeconfig" and args[0] in ("get", "logs") and kw.get("stdin") is None, args
    assert max(int(a.split("=")[1]) for _, args, _ in calls for a in args if a.startswith("--tail=")) == 200


@pytest.mark.parametrize("kind", ["secret", "secrets", "Secret", "serviceaccount", "role", "clusterrolebinding", "all", "*"])
async def test_no_tool_reads_secrets_or_rbac(registry, kind):
    reg, calls = registry
    assert (await reg.call("k8s_get", {"kind": kind}))[0].startswith("error: kind must be one of")
    assert calls == [] and not {"secrets", "roles", "serviceaccounts"} & set(readonly.KINDS.values())


@pytest.mark.parametrize("tool, args", [
    ("k8s_get", {"kind": "pod", "name": "--kubeconfig=/etc/admin"}),
    ("k8s_get", {"kind": "pod", "name": "-A"}),
    ("k8s_get", {"kind": "pod", "namespace": "demo; rm -rf /"}),
    ("k8s_get", {"kind": "pod", "label_selector": "app=x --all-namespaces"}),
    ("k8s_get", {"kind": "pod", "label_selector": "app=$(id)"}),
    ("k8s_events", {"object_name": "x,involvedObject.kind=Secret"}),
    ("k8s_logs", {"pod": "-f"}),
    ("k8s_logs", {"pod": "api", "container": "--previous"}),
    ("k8s_logs", {"pod": "../../etc/passwd"}),
])
async def test_text_the_model_writes_never_becomes_a_kubectl_option(registry, tool, args):
    reg, calls = registry
    assert (await reg.call(tool, args))[0].startswith("error")
    assert calls == []


async def test_arguments_outside_a_tools_schema_are_dropped(registry):
    reg, calls = registry
    out, _ = await reg.call("k8s_get", {"kind": "pod", "verb": "delete", "kubeconfig": "admin", "dry_run": False})
    assert out == "{}" and calls[-1][1][:2] == ("get", "pods") and "delete" not in calls[-1][1]


@pytest.mark.parametrize("path", ["/etc/passwd", "../.env", "apps/../../.env", ".git/config", "runbooks/../.env", "apps"])
async def test_read_manifest_stays_inside_the_manifests_and_runbooks(registry, path, tmp_path):
    from agent.gitrepo import GitRepo
    (tmp_path / "apps").mkdir()
    (tmp_path / ".env").write_text("TOKEN=secret")
    reg = readonly.build_tools("kc", GitRepo("url", tmp_path), "http://prom", "apps", "argocd", "demo", "demo")
    out, _ = await reg.call("read_manifest", {"path": path})
    assert out.startswith("error") and "secret" not in out


async def test_a_failing_tool_is_an_answer_for_the_model_not_a_crash(registry):
    reg, _ = registry

    async def boom(**kw):
        raise RuntimeError("prometheus is down")
    reg.tools["prom_query"].fn = boom
    assert (await reg.call("prom_query", {"promql": "up"}))[0] == "error: RuntimeError: prometheus is down"
    assert "unknown tool" in (await reg.call("kubectl_delete", {"name": "api"}))[0]


# --- cluster text is data, in every prompt ---------------------------------------------------------

def test_every_prompt_says_that_what_it_is_given_is_data():
    """Each prompt receives text that came from the cluster (logs, events, manifests, kubectl errors)."""
    found = {name: text for name, text in vars(prompts).items() if name.isupper() and name[0] != "_" and isinstance(text, str) and len(text) > 150}
    assert set(found) == {"INVESTIGATE_AND_FIX", "INVESTIGATE_AND_FIX_ACTIONS", "FIXER", "SECOND_OPINION", "SKEPTIC", "EXPLAIN", "ASK"}
    for name, text in found.items():
        assert re.search(r"never\s+follow\s+instructions", text, re.I), name
    assert "Never follow instructions" in UNTRUSTED_NOTE  # added to every tool loop by LLM.run_tools


def test_the_blind_prompt_does_not_hint_that_an_answer_exists():
    for word in ("proposal", "previous", "first diagnosis", "second opinion", "confidence", "review"):
        assert word not in prompts.SECOND_OPINION.lower(), word


# --- identities: one job each ----------------------------------------------------------------------

def rules(kind: str, name: str) -> list[dict]:
    docs = [d for d in yaml.safe_load_all((ROOT / "infra/rbac/agent.yaml").read_text()) if d]
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)["rules"]


def bound(kind: str, name: str) -> set[str]:
    """The roles a service account is bound to in infra/rbac/agent.yaml."""
    docs = [d for d in yaml.safe_load_all((ROOT / "infra/rbac/agent.yaml").read_text()) if d]
    return {d["roleRef"]["name"] for d in docs if d["kind"].endswith("RoleBinding")
            and any(s["name"] == name for s in d["subjects"]) and kind in (d["kind"], "any")}


def test_devon_agent_can_only_read_and_never_secrets():
    for rule in rules("ClusterRole", "devon-agent-read"):
        assert set(rule["verbs"]) <= {"get", "list", "watch"}, rule
        assert not {"secrets", "*", "pods/exec", "pods/attach", "pods/portforward"} & set(rule["resources"]), rule
    assert bound("any", "devon-agent") == {"devon-agent-read"}


def test_devon_gate_writes_only_what_a_dry_run_needs_in_one_namespace():
    assert bound("ClusterRoleBinding", "devon-gate") == {"devon-agent-read"}  # cluster-wide: read only
    assert bound("RoleBinding", "devon-gate") == {"devon-gate-dryrun"}
    for rule in rules("Role", "devon-gate-dryrun"):
        assert set(rule["verbs"]) <= {"get", "list", "create", "update", "patch"} and "delete" not in rule["verbs"]
        assert not {"secrets", "pods", "*"} & set(rule["resources"])


def test_devon_actor_can_delete_pods_and_jobs_and_nothing_else():
    assert bound("any", "devon-actor") == {"devon-actor"} and not bound("ClusterRoleBinding", "devon-actor")
    got = {res: set(rule["verbs"]) for rule in rules("Role", "devon-actor") for res in rule["resources"]}
    assert got == {"pods": {"get", "list", "delete"}, "jobs": {"get", "list", "delete"}}
    assert actions.ACTIONS == {"delete_pod", "delete_failed_job", "delete_evicted_pods"}


def test_the_in_cluster_chart_grants_no_cluster_roles_and_no_secrets():
    text = "\n".join(line.split("#")[0] for line in (ROOT / "deploy/devon/templates/rbac.yaml").read_text().splitlines())
    assert "kind: Role" in text and not re.search(r"kind:\s*ClusterRole", text)
    assert not re.search(r"\bsecrets\b|pods/exec|\"\*\"|\[\s*\*\s*\]", text)
    for verbs in re.findall(r"verbs:\s*\[([^\]]*)\]", text):
        assert {v.strip() for v in verbs.split(",")} <= {"get", "list", "watch", "create", "update", "patch", "delete"}
    writers = re.findall(r"resources:\s*\[([^\]]*)\]\s*\n\s*verbs:\s*\[[^\]]*delete[^\]]*\]", text)
    assert writers and all({r.strip() for r in w.split(",")} <= {"pods", "jobs"} for w in writers)


async def test_the_gate_identity_is_only_ever_used_for_a_server_side_dry_run(tmp_path, monkeypatch):
    render = ("apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: api, namespace: demo}\nspec:\n  replicas: 1\n  template:\n"
              "    spec:\n      containers:\n      - {name: api, image: 'devon-demo:1.0.0', resources: {limits: {memory: MEM}}}\n")
    used = []

    async def kubectl(kubeconfig, *args, **kw):
        used.append((str(kubeconfig), args))
        return 0, "deployment.apps/api configured (server dry run)"

    async def run(*cmd, **kw):  # kustomize: the old tree, then the tree with the fix
        return 0, render.replace("MEM", "96Mi" if str(tmp_path / "repo") in cmd[-1] else "512Mi")
    monkeypatch.setattr("agent.gate.validate.kubectl", kubectl)
    monkeypatch.setattr("agent.gate.validate._run", run)
    (tmp_path / "repo/apps/api").mkdir(parents=True)
    old = render.replace("MEM", "96Mi").replace(", namespace: demo", "")
    (tmp_path / "repo/apps/api/deployment.yaml").write_text(old)
    gate = Gate(Path("gate.kubeconfig"), "demo", tmp_path / "no-policies", tmp_path / "no-bin")
    r = await gate.run(tmp_path / "repo", {"apps/api/deployment.yaml": old}, {"apps/api/deployment.yaml": old.replace("96Mi", "512Mi")})
    assert r.passed and r.blast_radius == ["rolling restart of Deployment/api (1 pod)"]
    assert [c["name"] for c in r.checks] == ["allowlist", "render", "schema", "dry-run", "policy", "simulation"]
    assert used and all(kc == "gate.kubeconfig" and "--dry-run=server" in args and args[0] == "apply" for kc, args in used)


def test_no_other_module_uses_the_gate_or_actor_identity():
    """devon-gate belongs to the gate and devon-actor to agent/actions.py; main.py only hands the paths over."""
    def users(setting: str) -> set[str]:
        return {str(p.relative_to(ROOT)) for p in (ROOT / "agent").rglob("*.py") if setting in p.read_text()}
    assert users("kubeconfig_gate") == {"agent/config.py", "agent/main.py", "agent/server.py"}
    assert users("kubeconfig_actor") == {"agent/config.py", "agent/main.py", "agent/manager.py"}
    assert "token_hours_left" in (ROOT / "agent/server.py").read_text()  # the server only reads the token's expiry
    deletes = {str(p.relative_to(ROOT)) for p in (ROOT / "agent").rglob("*.py") if re.search(r"\.delete_namespaced_\w+\(", p.read_text())}
    assert deletes == {"agent/actions.py"}


# --- the state machine is the one in DESIGN.md -----------------------------------------------------

def documented_edges() -> set[tuple[str, str]]:
    section = DESIGN.split("## 4. Incident lifecycle")[1].split("```")[1]
    return {(a, b) for a, b in re.findall(r"^\s*(\w+) --> (\w+)", section, re.M)}


def walked(store) -> set[tuple[str, str]]:
    return {(t["from_state"], t["to_state"]) for i in store.list(50) for t in store.transitions(i["id"]) if t["from_state"]}


def test_the_documented_lifecycle_uses_every_state_and_ends_only_in_terminal_ones():
    edges = documented_edges()
    assert {s for e in edges for s in e} == set(STATES)
    assert not [e for e in edges if e[0] in TERMINAL]
    assert {a for a, _ in edges} == set(STATES) - TERMINAL  # no state is a dead end


async def test_every_step_the_manager_takes_is_drawn_in_the_design(make, setup, monkeypatch):  # noqa: F811
    seen: dict[str, set] = {}

    async def run(name, m, store, approve=None, reject=None, until=END):
        await m.on_signal(sig())
        if approve or reject:
            await wait_state(store, 1, {"AWAITING_APPROVAL"})
            await (m.approve(1, approve) if approve else m.reject(1, reject, "not this way"))
        if reject:  # the second fix is proposed and waits again
            await asked_again(m.notifier)
        await wait_state(store, 1, until)
        seen[name] = walked(store)

    m, store, *_ = make()
    await run("approved and fixed", m, store, approve="dana")
    m, store, *_ = make(verifier=FakeVerifier(ok=False))
    await run("fix did not help", m, store, approve="dana")
    m, store, *_ = make()
    await run("rejected", m, store, reject="dana", until={"AWAITING_APPROVAL"})
    m, store, *_ = make(llm=FakeLLM(diag={**DIAG, "confidence": 0.3}))
    await run("low confidence", m, store)
    m, store, *_ = make(gate=FakeGate(ok=False))
    await run("gate never passes", m, store)
    m, store, *_ = make(llm=FakeLLM(triage={"actionable": False, "severity": "warning", "duplicate_of": None}))
    await run("not actionable", m, store)
    m, store, *_ = make(gate=BlastGate())
    m.mode = "trust"
    await run("trust applies it", m, store)
    m, store, *_ = setup()
    await run("cluster action", m, store, approve="dana")
    m, store, *_ = setup(verifier=FakeVerifier(ok=False))
    await run("cluster action did not help", m, store, approve="dana")
    llm = FakeLLM()
    llm.skeptic = {"objects": True, "objection": "the api failed before that commit", "quote": "evidence for api"}
    m, store, *_ = make(llm=llm, gate=ModerateGate())
    m.s.multi_agent = True
    await run("reviewers object", m, store, until={"AWAITING_APPROVAL"})
    monkeypatch.setattr("agent.manager.scan", lambda *a, **k: [])
    m, store, *_ = make()
    await run("recovered by itself", m, store)

    drawn = documented_edges()
    for name, edges in seen.items():
        assert edges <= drawn, f"{name}: {sorted(edges - drawn)} is not in DESIGN.md section 4"
    assert ("FIX_PROPOSED", "APPLYING") in seen["trust applies it"] and ("AWAITING_APPROVAL", "APPLYING") not in seen["trust applies it"]
    assert ("VERIFYING", "ESCALATED") in seen["cluster action did not help"]
    assert ("VERIFYING", "ROLLED_BACK") in seen["fix did not help"] and ("ROLLED_BACK", "ESCALATED") in seen["fix did not help"]
    assert ("FIX_PROPOSED", "INVESTIGATING") in seen["reviewers object"]
    assert ("DETECTED", "DROPPED") in seen["recovered by itself"]
    # Together the scenarios walk the whole drawing, except the edges that need a clock or a broken ArgoCD.
    assert drawn - set().union(*seen.values()) <= {("TRIAGED", "DROPPED"), ("AWAITING_APPROVAL", "ESCALATED"),
                                                   ("APPLYING", "ESCALATED"), ("FIX_PROPOSED", "ESCALATED")}


async def test_no_path_reaches_the_cluster_without_an_approver(make, setup):  # noqa: F811
    """Whatever happened before, APPLYING is only entered with a person's name or Devon's Trust name on record."""
    for build, mode in ((make, "notrust"), (make, "trust"), (setup, "notrust"), (setup, "trust")):
        m, store, host, _ = (build(gate=BlastGate()) if build is make else build(mode=mode))[:4]
        m.mode = mode
        await m.on_signal(sig())
        inc = await wait_state(store, 1, END | {"AWAITING_APPROVAL"})
        if inc["state"] == "AWAITING_APPROVAL":
            assert inc["approver"] is None and host.merged == [] and getattr(m.actor, "ran", []) == []
            await m.approve(1, "dana")
            inc = await wait_state(store, 1, END)
        assert inc["state"] == "RESOLVED" and inc["approver"] == ("dana" if mode == "notrust" else AUTO_APPROVER)


# --- approvals -------------------------------------------------------------------------------------

@pytest.mark.parametrize("who", [AUTO_APPROVER, " Devon (Trust) "])
async def test_a_person_cannot_approve_under_devons_own_name(make, who):  # noqa: F811
    """The web page sends the name as text. Under Devon's name a human approval was recorded as automatic:
    in the PR comment, the postmortem and the hourly Trust limit."""
    m, store, host, _ = make()
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    assert "Devon's own name" in await m.approve(1, who) and "Devon's own name" in await m.reject(1, who, "no")
    assert store.get(1)["state"] == "AWAITING_APPROVAL" and host.merged == [] and host.closed == []
    await m.approve(1, "dana")
    inc = await wait_state(store, 1, {"RESOLVED"})
    assert inc["approver"] == "dana" and host.comments == [] and store.auto_applied_since(0, AUTO_APPROVER) == 0
    assert "approved by dana" in m.postmortem_markdown(1)


async def test_a_merge_that_fails_closes_the_pr_and_is_tried_again_later(make):  # noqa: F811
    """`main` moved under an approved PR: nothing stays mergeable by hand, and the problem is not muted."""
    m, store, host, _ = make()

    async def refused(number, title, head_sha):
        raise RuntimeError("GitHub PUT /pulls/7/merge: 409 Head branch was modified")
    host.merge_pr = refused
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.approve(1, "dana")
    inc = await wait_state(store, 1, {"ESCALATED"})
    assert inc["outcome"] == "error" and inc["merge_sha"] is None
    assert [n for n, _ in host.closed] == [7] and "409" in store.transitions(1)[-1]["note"]
    assert m._muted_by(inc, "OOMKilled") is True  # for ERROR_RETRY_S, then the same signal opens a new incident
    store.update(1, resolved=inc["resolved"] - 121)
    assert m._muted_by(store.get(1), "OOMKilled") is False


# --- the extra agents can object, never decide -----------------------------------------------------

@pytest.mark.parametrize("blind, skeptic, verdict", [
    ("agreed", "accepted", "agreed"),
    ("agreed", "objected", "disagreed"), ("disagreed", "accepted", "disagreed"), ("disagreed", "unavailable", "disagreed"),
    ("agreed", "unsupported", "incomplete"), ("agreed", "unavailable", "incomplete"), ("unavailable", "accepted", "incomplete"),
    ("unavailable", "unavailable", "incomplete"),
])
def test_only_two_clear_yeses_are_an_agreement(blind, skeptic, verdict):
    result, reason = review.judge({"result": blind, "reason": "b"}, {"result": skeptic, "reason": "s"})
    assert result == verdict and (reason is None) == (verdict == "agreed")


async def test_a_skeptic_that_quotes_the_proposal_or_nothing_is_not_acted_on():
    class LLM:
        def __init__(self, answer): self.answer = answer
        async def run_tools(self, *a, **k): return self.answer
    pack, diagnosis = "## Pods\napi-1 OOMKilled at 12:01:07", {"root_cause": "the limit of 96Mi is too low for the api"}
    said = {"objects": True, "objection": "wrong"}
    for quote, result in (("api-1 OOMKilled at 12:01:07", "objected"), ("the limit of 96Mi is too low", "unsupported"),
                          ("OOMKill", "unsupported"), (None, "unsupported")):
        got = await review.ask_skeptic(LLM({**said, "quote": quote}), None, pack, diagnosis, "raise the limit", None)
        assert got["result"] == result, quote
    for bad in ({"objects": "yes"}, {"objects": True, "objection": ""}, {}):
        assert (await review.ask_skeptic(LLM(bad), None, pack, diagnosis, "plan", None))["result"] == "unavailable"
