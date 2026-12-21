"""Points of failure found in the 2026-12-21 audit, one test per fix. No cluster; git runs on local
repos in tmp_path."""

import asyncio
import base64
import json
import subprocess
import time

import pytest

from agent import manager as manager_mod
from agent.evidence import _trouble
from agent.gitrepo import GitError, GitRepo
from agent.kube import token_hours_left
from agent.llm.client import LLMError
from agent.signals import Signal
from agent.verify import Verifier
from tests.test_manager import FakeLLM, make, sig, wait_state  # noqa: F401  (fixture)


# --- manager ------------------------------------------------------------------------

async def test_changing_counters_in_summaries_do_not_defeat_dedup(make):  # noqa: F811
    m, store, *_ = make()
    iid = store.create("demo/api", "demo", "api", "critical", "x")
    for n in range(5):
        m._attach(iid, Signal("probe", "demo", "api", "ProbeFailed", f"api: check failing ({n}x)"))
    assert len(store.signals(iid)) == 1


class DownLLM(FakeLLM):
    async def run_tools(self, *a, **k):
        raise LLMError("429 rate limited")


async def test_a_model_outage_does_not_mute_the_problem_for_good(make, monkeypatch):  # noqa: F811
    m, store, *_ = make(llm=DownLLM())
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"ESCALATED"})
    assert inc["outcome"] == "error"
    m._seen.clear()
    await m.on_signal(sig())          # right after: still the same failed attempt
    assert store.get(2) is None
    monkeypatch.setattr(manager_mod, "ERROR_RETRY_S", 0)
    m._seen.clear()
    await m.on_signal(sig())          # later: investigated again
    assert store.get(2) is not None


async def test_unanswered_approval_closes_the_pr(make, monkeypatch):  # noqa: F811
    monkeypatch.setattr(manager_mod, "APPROVAL_TIMEOUT_S", 0.05)
    m, store, host, _ = make()
    await m.on_signal(sig())
    await wait_state(store, 1, {"ESCALATED"})
    assert host.closed and host.closed[0][0] == 7 and "escalated" in host.closed[0][1]


async def test_rejected_pr_is_not_closed_twice(make):  # noqa: F811
    m, store, host, _ = make()
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.reject(1, "bob", "no")
    for _ in range(150):  # wait for the second proposal, not the first one still on record
        if store.get(1)["attempts"] == 2 and 1 in m.decisions and not m.decisions[1].done():
            break
        await asyncio.sleep(0.02)
    await m.reject(1, "bob", "still no")
    await wait_state(store, 1, {"ESCALATED"})
    assert [n for n, _ in host.closed] == [7]  # both attempts reuse the fake PR number 7; closed once


async def test_restart_closes_unapproved_prs_and_flags_unverified_merges(make):  # noqa: F811
    m, store, host, _ = make()
    a = store.create("demo/api", "demo", "api", "critical", "x")
    store.update(a, state="AWAITING_APPROVAL", pr_number=11)
    b = store.create("demo/redis", "demo", "redis", "critical", "y")
    store.update(b, state="VERIFYING", pr_number=12, merge_sha="abcdef1234")
    m.recover_after_restart()
    await m.close_stale_prs()
    assert [n for n, _ in host.closed] == [11]
    assert "closed" in store.transitions(a)[-1]["note"]
    assert "merged but not verified" in store.transitions(b)[-1]["note"]


async def test_old_unhealthy_events_do_not_keep_an_incident_alive(make, monkeypatch):  # noqa: F811
    m, store, *_ = make()
    iid = store.create("demo/api", "demo", "api", "warning", "x")
    old = Signal("sweep", "demo", "api", "ProbeFailing", "api: Unhealthy", ts=time.time() - 120, obj="Pod/api-1")
    monkeypatch.setattr(manager_mod, "scan", lambda *a, **k: [old])
    assert not await m._still_happening(store.get(iid))
    fresh = Signal("sweep", "demo", "api", "ProbeFailing", "api: Unhealthy", ts=time.time(), obj="Pod/api-1")
    monkeypatch.setattr(manager_mod, "scan", lambda *a, **k: [fresh])
    assert await m._still_happening(store.get(iid))
    state = Signal("sweep", "demo", "api", "CrashLoopBackOff", "api crash")  # current state, not an event
    monkeypatch.setattr(manager_mod, "scan", lambda *a, **k: [state])
    assert await m._still_happening(store.get(iid))


async def test_postmortem_of_an_action_only_fix_blames_no_commit(make):  # noqa: F811
    m, store, *_ = make()
    iid = store.create("demo/api", "demo", "api", "warning", "x")
    store.update(iid, diagnosis={"root_cause": "pod wedged", "fix_class": "none"},
                 actions={"steps": [], "results": [{"kind": "Pod", "name": "api-1", "namespace": "demo", "type": "delete_pod",
                                                    "outcome": "deleted", "ts": time.time(), "reason": "wedged"}]})
    md = m.postmortem_markdown(iid)
    assert "No change in git caused this" in md and "passed review" not in md


# --- evidence -------------------------------------------------------------------------

def pod(name, restarts=0, ready=True, waiting=False):
    return {"metadata": {"name": name}, "status": {
        "phase": "Running", "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        "containerStatuses": [{"restartCount": restarts, "state": {"waiting": {"reason": "X"}} if waiting else {"running": {}}}]}}


def test_evidence_reads_the_wedged_pod_not_a_healthy_sibling():
    pods = [pod("api-healthy"), pod("api-wedged", ready=False), pod("api-other")]
    assert max(pods, key=_trouble)["metadata"]["name"] == "api-wedged"
    pods.append(pod("api-crashing", restarts=4, waiting=True))
    assert max(pods, key=_trouble)["metadata"]["name"] == "api-crashing"


# --- git ----------------------------------------------------------------------------------

def sh(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    (seed / "apps").mkdir()
    (seed / "apps/a.yaml").write_text("v: 1\n")
    sh(seed, "add", "-A")
    sh(seed, "commit", "-q", "-m", "seed")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    return origin, seed


def repo_for(tmp_path, origin):
    return GitRepo(str(origin), tmp_path / "work/clone")


async def test_a_conflicting_revert_leaves_the_clone_usable(tmp_path, remote):
    origin, seed = remote
    r = repo_for(tmp_path, origin)
    await r.sync()
    (seed / "apps/a.yaml").write_text("v: 2\n")
    sh(seed, "commit", "-qam", "fix")
    fix = sh(seed, "rev-parse", "HEAD")
    (seed / "apps/a.yaml").write_text("v: 3\n")
    sh(seed, "commit", "-qam", "later change to the same line")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    with pytest.raises(GitError):
        await r.revert(fix, "revert")
    head = await r.sync()  # used to fail forever: "you need to resolve your current index first"
    assert head == sh(seed, "rev-parse", "HEAD") and r.read("apps/a.yaml") == "v: 3\n"


async def test_changed_since_sees_new_manifests_but_not_postmortems(tmp_path, remote):
    origin, seed = remote
    r = repo_for(tmp_path, origin)
    base = await r.sync()
    (seed / "runbooks").mkdir()
    (seed / "runbooks/pm.md").write_text("x\n")
    sh(seed, "add", "-A")
    sh(seed, "commit", "-qm", "postmortem")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    assert await r.changed_since(base, "apps") == []
    (seed / "apps/a.yaml").write_text("v: 2\n")
    sh(seed, "commit", "-qam", "someone edits the manifest")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    assert await r.changed_since(base, "apps") == ["apps/a.yaml"]
    assert r.read("apps/a.yaml") == "v: 1\n"  # the checkout other incidents read is untouched


async def test_pr_branches_never_touch_the_main_checkout(tmp_path, remote):
    origin, _ = remote
    r = repo_for(tmp_path, origin)
    await r.sync()
    sha = await r.commit_branch("devon/incident-1-1", {"apps/a.yaml": "v: 9\n"}, "fix")
    assert r.read("apps/a.yaml") == "v: 1\n"  # what other incidents read meanwhile
    assert sh(tmp_path, "--git-dir", str(origin), "rev-parse", "devon/incident-1-1") == sha
    assert not list((tmp_path / "work").glob(".wt-*"))
    with pytest.raises(GitError):
        await r.commit_branch("devon/x", {"apps/../../evil": "x"}, "nope")


async def test_is_ancestor(tmp_path, remote):
    origin, seed = remote
    r = repo_for(tmp_path, origin)
    first = await r.sync()
    (seed / "apps/a.yaml").write_text("v: 2\n")
    sh(seed, "commit", "-qam", "next")
    sh(seed, "push", "-q", "origin", "HEAD:main")
    second = sh(seed, "rev-parse", "HEAD")
    assert await r.is_ancestor(first, second) and not await r.is_ancestor(second, first)


# --- verify -------------------------------------------------------------------------------

async def test_sync_of_a_later_commit_counts(monkeypatch):
    app = {"status": {"sync": {"status": "Synced", "revision": "bbbbbbbbbbbb"}, "operationState": {}}}
    kube = type("K", (), {"argo_app": lambda self, ns, name: app})()

    async def ancestor(sha, desc):
        return sha.startswith("aaaa") and desc.startswith("bbbb")
    v = Verifier(kube, None, ["demo"], "argocd", "demo", "http://am", is_ancestor=ancestor)
    ok, detail = await v.wait_synced("aaaaaaaaaaaa", timeout=5)
    assert ok and "contains aaaaaaaa" in detail


# --- tokens ---------------------------------------------------------------------------------

def jwt(exp: float) -> str:
    part = base64.urlsafe_b64encode(json.dumps({"exp": int(exp)}).encode()).decode().rstrip("=")
    return f"h.{part}.s"


def test_token_expiry_is_read_from_the_kubeconfig(tmp_path):
    kc = tmp_path / "kc"
    kc.write_text(f"users: [{{name: u, user: {{token: {jwt(time.time() + 7200)}}}}}]\n")
    assert 1.9 < token_hours_left(kc) <= 2.0
    tok = tmp_path / "token"
    tok.write_text(jwt(time.time() - 60))
    kc.write_text(f"users: [{{name: u, user: {{tokenFile: {tok}}}}}]\n")
    assert token_hours_left(kc) < 0
    assert token_hours_left(tmp_path / "missing") is None


async def test_missing_confidence_escalates_with_the_root_cause(make):  # noqa: F811
    from tests.test_manager import DIAG
    m, store, host, notifier = make(llm=FakeLLM(diag={**DIAG, "confidence": None}))
    await m.on_signal(sig())
    await wait_state(store, 1, {"ESCALATED"})
    note = store.transitions(1)[-1]["note"]
    assert "limit too low" in note and "no valid diagnosis confidence" in note
    assert notifier.approvals == [] and host.merged == []


async def test_commit_author_comes_from_git_and_unknown_commits_name_nobody(tmp_path, remote):
    origin, seed = remote
    r = repo_for(tmp_path, origin)
    head = await r.sync()
    who = await r.commit_author(head[:7])
    assert who == {"name": "t", "ts": int(sh(seed, "show", "-s", "--format=%at", "HEAD"))}
    for bad in ("deadbeef", None, "--help", "HEAD", 1234567):
        assert await r.commit_author(bad) is None
