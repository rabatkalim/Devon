"""Cluster actions through the incident manager: asked for in NoTrust, automatic in Trust,
re-checked before they run, and never a way around the allowlist."""

import asyncio

import pytest
from kubernetes.client.exceptions import ApiException

from agent.actions import NEVER
from agent.config import Settings
from agent.llm import prompts
from agent.store import Store
from agent.trust import AUTO_APPROVER
from tests.test_actions import WEDGED, act, pod
from tests.test_manager import DIAG, FakeGate, FakeLLM, FakeVerifier, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_trust import BlastGate

WEDGE = {**DIAG, "fix_class": "none", "suspect_commit": None, "root_cause": "api-1 is wedged",
         "actions": [act("delete_pod", "Pod/api-1")]}
END = {"RESOLVED", "ESCALATED"}
STOP = END | {"AWAITING_APPROVAL"}


async def asked_again(notifier, times=2):
    for _ in range(150):
        if len(notifier.approvals) >= times:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"asked {len(notifier.approvals)} time(s)")


class FakeKube:
    def __init__(self, pods=WEDGED): self._pods = list(pods)
    def pods(self, ns): return list(self._pods)
    def jobs(self, ns): return []


class FakeActor:
    def __init__(self, error=None): self.ran, self.error = [], error
    def run(self, step):
        if self.error:
            raise self.error
        self.ran.append(step["name"])
        return "deleted"


@pytest.fixture
def setup(make):  # noqa: F811
    def _setup(diag=WEDGE, mode="notrust", enabled=True, actor=None, **kw):
        llm = FakeLLM(diag=diag)
        m, store, host, notifier = make(llm=llm, **kw)
        m.kube, m.actor, m.mode, m.s.actions_enabled = FakeKube(), actor or FakeActor(), mode, enabled
        host.bodies = []
        open_pr = host.open_pr

        async def record(branch, title, body):
            host.bodies.append(body)
            return await open_pr(branch, title, body)
        host.open_pr = record
        return m, store, host, notifier, llm
    return _setup


async def test_notrust_asks_then_deletes_exactly_one_pod(setup):
    m, store, host, notifier, _ = setup()
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"AWAITING_APPROVAL"} | END)
    assert inc["state"] == "AWAITING_APPROVAL" and notifier.approvals == [1] and m.actor.ran == []
    assert inc["pr_number"] is None and host.bodies == [] and "delete Pod/api-1" in inc["fix"]["title"]
    assert "running the cluster action" in await m.approve(1, "alice")
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "RESOLVED" and inc["approver"] == "alice" and m.actor.ran == ["api-1"] and host.merged == []
    assert [t["to_state"] for t in store.transitions(1)] == [
        "DETECTED", "TRIAGED", "INVESTIGATING", "FIX_PROPOSED", "AWAITING_APPROVAL", "APPLYING", "VERIFYING", "RESOLVED"]
    assert any(s["kind"] == "action" and s["name"] == "delete Pod/api-1" for s in store.steps(1))
    md = m.postmortem_markdown(1)
    assert "delete Pod/api-1: deleted" in md and "(no PR), approved by alice." in md and "merged as" not in md


async def test_trust_acts_without_asking_and_counts_as_automatic(setup):
    m, store, host, notifier, _ = setup(mode="trust")
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "RESOLVED" and inc["approver"] == AUTO_APPROVER
    assert m.actor.ran == ["api-1"] and notifier.approvals == [] and host.bodies == [] and host.merged == []
    assert store.auto_applied_since(0, AUTO_APPROVER) == 1 and store.actions_since(0) == 1


async def test_trust_with_low_confidence_still_asks(setup):
    m, store, *_ = setup(diag={**WEDGE, "confidence": 0.8}, mode="trust")
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"AWAITING_APPROVAL"} | END)
    assert inc["state"] == "AWAITING_APPROVAL" and "confidence 0.8" in inc["trust_reason"] and m.actor.ran == []


async def test_actions_are_off_by_default(setup):
    assert Settings(_env_file=None).actions_enabled is False
    assert "actions" not in prompts.INVESTIGATE_AND_FIX and "delete_pod" in prompts.INVESTIGATE_AND_FIX_ACTIONS
    m, store, *_ = setup(enabled=False, mode="trust")
    await m.on_signal(sig())
    assert (await wait_state(store, 1, {"AWAITING_APPROVAL"} | END))["state"] == "ESCALATED" and m.actor.ran == []


@pytest.mark.parametrize("action, expected", [
    (act("delete_pvc", "PersistentVolumeClaim/data"), "never done automatically"),
    (act("delete_pod", "Pod/redis-0"), "not to this incident's workload"),
    (act("rollout_restart", "Deployment/api"), "not an allowed action"),
])
async def test_refused_action_never_runs_even_in_trust(setup, action, expected):
    m, store, _, notifier, llm = setup(diag={**WEDGE, "actions": [action]}, mode="trust")
    await m.on_signal(sig())
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "ESCALATED" and m.actor.ran == [] and notifier.approvals == []
    assert expected in llm.feedback[1]  # the refusal went back to the model, like a failed gate


async def test_action_is_rechecked_after_approval(setup):
    m, store, *_ , llm = setup(diag={**WEDGE, "actions": [act("delete_pod", "Pod/api-2")]})
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    m.kube._pods = [pod("api-1", ready=False), pod("api-2"), pod("api-3", ready=False)]  # api-2 is now the last one up
    await m.approve(1, "alice")
    await wait_state(store, 1, END)
    assert m.actor.ran == [] and "last ready pod" in llm.feedback[1]


async def test_a_pod_replaced_under_the_same_name_is_not_deleted(setup):
    m, store, _, notifier, llm = setup()
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    m.kube._pods = [pod("api-1", ready=False, uid="new"), pod("api-2"), pod("api-3")]
    await m.approve(1, "alice")
    await asked_again(notifier)  # the new pod is a new decision: Devon asks again instead of acting
    assert m.actor.ran == [] and "the approved objects are gone" in llm.feedback[1]


async def test_rejection_goes_back_to_the_model(setup):
    m, store, _, notifier, llm = setup()
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.reject(1, "bob", "leave it, I am debugging that pod")
    await asked_again(notifier)
    assert m.actor.ran == [] and "debugging that pod" in llm.feedback[1]


async def test_action_that_does_not_help_escalates_without_a_revert(setup):
    m, store, *_ = setup(verifier=FakeVerifier(ok=False))
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.approve(1, "alice")
    await wait_state(store, 1, END)
    tr = store.transitions(1)
    assert "ROLLED_BACK" not in [t["to_state"] for t in tr] and "nothing to revert" in tr[-1]["note"]


async def test_hourly_action_limit(setup):
    m, store, *_ = setup(mode="trust")
    m.s.max_actions_per_hour = 0
    await m.on_signal(sig())
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "ESCALATED" and m.actor.ran == [] and "rate limit" in store.transitions(1)[-1]["note"]


async def test_refused_delete_escalates(setup):
    m, store, *_ = setup(mode="trust", actor=FakeActor(ApiException(status=403, reason="Forbidden")))
    await m.on_signal(sig())
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "ESCALATED" and "cluster action failed: delete Pod/api-1: Forbidden" in store.transitions(1)[-1]["note"]


async def test_missing_actor_identity_escalates_before_asking(setup, tmp_path):
    m, store, _, notifier, _ = setup()
    m.actor, m.s.kubeconfig_actor = None, tmp_path / "devon-actor.kubeconfig"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, END | {"AWAITING_APPROVAL"})
    assert inc["state"] == "ESCALATED" and notifier.approvals == []
    assert "cluster actions are unavailable" in store.transitions(1)[-1]["note"]


MIXED = {**DIAG, "actions": [act("delete_pod", "Pod/api-1")]}


async def test_manifest_fix_with_actions_is_one_pr_and_acts_after_merge(setup):
    m, store, host, *_ = setup(diag=MIXED)
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    assert "**After merge, Devon will:**\n- delete Pod/api-1: r" in host.bodies[0] and m.actor.ran == []
    assert "merging" in await m.approve(1, "alice")
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "RESOLVED" and host.merged == [7] and m.actor.ran == ["api-1"]
    assert "delete Pod/api-1: deleted" in m.postmortem_markdown(1)


async def test_action_after_merge_is_skipped_when_the_rollout_replaced_the_pod(setup):
    m, store, host, *_ = setup(diag=MIXED)
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    m.kube._pods = [pod("api-9"), pod("api-2"), pod("api-3")]
    await m.approve(1, "alice")
    inc = await wait_state(store, 1, END)
    assert inc["state"] == "RESOLVED" and m.actor.ran == []
    assert any(s["name"] == "skipped after merge" for s in store.steps(1))


async def test_trust_mixed_fix_requires_approval_before_either_operation(setup):
    m, store, host, notifier, _ = setup(diag=MIXED, mode="trust", gate=BlastGate())
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "AWAITING_APPROVAL" and notifier.approvals == [1]
    assert inc["fix"]["assessment"]["level"] == "complex"
    assert not host.merged and not m.actor.ran
    await m.approve(1, "alice")
    assert (await wait_state(store, 1, END))["state"] == "RESOLVED"
    assert len(host.bodies) == 1 and "**After merge, Devon will:**" in host.bodies[0]
    assert host.merged == [7] and m.actor.ran == ["api-1"]


@pytest.mark.parametrize("mode", ["trust", "notrust"])
async def test_manifest_fix_with_a_pvc_delete_is_never_applied(setup, mode):
    diag = {**DIAG, "actions": [act("delete_pvc", "PersistentVolumeClaim/data")]}
    m, store, host, notifier, llm = setup(diag=diag, mode=mode, gate=BlastGate())
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "ESCALATED"
    assert host.bodies == [] and host.merged == [] and m.actor.ran == [] and notifier.approvals == []
    assert NEVER in llm.feedback[1]


async def test_mixed_fix_that_fails_the_gate_runs_no_action(setup):
    m, store, host, notifier, _ = setup(diag=MIXED, mode="trust", gate=FakeGate(ok=False))
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "ESCALATED"
    assert host.bodies == [] and host.merged == [] and m.actor.ran == [] and notifier.approvals == []


@pytest.mark.parametrize("extra", [{"escalate_reason": "application bug, roll back the release"}, {"confidence": 0.5}])
async def test_action_is_not_run_when_the_model_escalates_or_is_unsure(setup, extra):
    m, store, host, notifier, _ = setup(diag={**WEDGE, **extra}, mode="trust")
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "ESCALATED" and m.actor.ran == [] and notifier.approvals == []


async def test_notrust_switch_stops_an_automatic_cluster_action(setup):
    m, store, _, notifier, _ = setup(mode="trust")
    kube_pods = m.kube.pods

    def switch_off_then_read(ns):  # the switch lands while the incident is being handled
        m.mode = "notrust"
        return kube_pods(ns)
    m.kube.pods = switch_off_then_read
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "AWAITING_APPROVAL" and m.actor.ran == [] and "switched off" in inc["trust_reason"]


async def test_automatic_actions_share_the_hourly_cap_with_automatic_merges(setup):
    m, store, _, notifier, _ = setup(mode="trust")
    m.s.trust_max_auto_per_hour = 1
    earlier = store.create("demo/web", "demo", "web", "critical", "earlier auto-merged fix", mode="trust")
    store.update(earlier, approver=AUTO_APPROVER)
    store.transition(earlier, "APPLYING", "applied automatically in Trust mode")
    await m.on_signal(sig())
    iid = earlier + 1
    inc = await wait_state(store, iid, STOP)
    assert inc["state"] == "AWAITING_APPROVAL" and m.actor.ran == [] and "limit of 1" in inc["trust_reason"]
    assert notifier.approvals == [iid]


def test_old_database_gets_the_actions_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    Store(path).create("demo/api", "demo", "api", "critical", "t")
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE incidents DROP COLUMN actions")
    db.commit()
    db.close()
    store = Store(path)
    store.update(1, actions={"steps": [], "results": []})
    assert store.get(1)["actions"] == {"steps": [], "results": []}
