"""Devon's memory: lessons from finished incidents, recall for new ones, rules from approvers."""

import asyncio
import json
import time

from agent.memory import Memory
from agent.signals import Signal
from agent.store import Store
from tests.test_manager import FakeLLM, make, sig, wait_state  # noqa: F401  (make is a fixture)


def finished(store, workload="api", state="RESOLVED", symptoms=("OOMKilled",), files=("apps/api/deployment.yaml",),
             ns="demo", **extra):
    iid = store.create(f"k-{workload}-{time.time()}", ns, workload, "critical", "t")
    for sym in symptoms:
        store.add_signal(iid, Signal("watch", ns, workload, sym, f"{workload}: {sym}", "critical", ["e"]))
    store.update(iid, diagnosis={"root_cause": f"{workload} limit too low", "fix_class": "resources"},
                 fix={"title": f"{workload}: restore memory", "new_files": {f: "x" for f in files}}, pr_number=10, **extra)
    store.transition(iid, state, "done")
    store.update(iid, resolved=time.time() if state == "RESOLVED" else None)
    return iid


def test_a_resolved_incident_becomes_a_lesson_with_what_worked():
    store = Store(":memory:")
    mem = Memory(store)
    iid = finished(store)
    les = mem.record(iid)
    assert les["outcome"] == "resolved" and les["symptoms"] == ["OOMKilled"]
    assert les["files"] == ["apps/api/deployment.yaml"] and "api: restore memory (PR #10)" in les["worked"]
    assert mem.lessons()[0]["incident_id"] == iid


def test_what_was_refused_is_remembered_and_dropped_incidents_teach_nothing():
    store = Store(":memory:")
    mem = Memory(store)
    iid = store.create("k", "demo", "redis", "critical", "t")
    store.add_signal(iid, Signal("watch", "demo", "redis", "NoEndpoints", "x", "critical", []))
    store.update(iid, diagnosis={"root_cause": "port renamed", "fix_class": "selector"}, fix={"title": "f"})
    store.transition(iid, "INVESTIGATING", "rejected by rani: keep the port name, fix the Service")
    store.add_step(iid, "gate", "validation", json.dumps([{"name": "allowlist", "ok": False, "detail": "ports not allowed"},
                                                          {"name": "render", "ok": True, "detail": ""}]))
    store.transition(iid, "ESCALATED", "no acceptable fix after 2 attempts")
    les = mem.record(iid)
    assert les["outcome"] == "escalated" and not les["worked"]
    assert any("rejected by rani: keep the port name" in f for f in les["failed"])
    assert any("allowlist check: ports not allowed" in f for f in les["failed"])
    dropped = store.create("k2", "demo", "api", "warning", "t")
    store.transition(dropped, "DROPPED", "recovered")
    assert mem.record(dropped) is None
    errored = finished(store, state="ESCALATED", outcome="error")
    assert mem.record(errored) is None  # Devon's own failure (model down), not a lesson about the cluster


def test_recall_ranks_by_overlap_and_ignores_unrelated_incidents():
    store = Store(":memory:")
    mem = Memory(store)
    same = finished(store, "api", symptoms=("OOMKilled", "CrashLoopBackOff"))
    other_wl = finished(store, "redis", symptoms=("OOMKilled",), files=("apps/redis/deployment.yaml",))
    unrelated = finished(store, "frontend", symptoms=("ImagePullBackOff",), files=("apps/frontend/deployment.yaml",))
    elsewhere = finished(store, "api", ns="shop")
    for i in (same, other_wl, unrelated, elsewhere):
        mem.record(i)
    hits = mem.recall("demo", "api", {"OOMKilled", "CrashLoopBackOff"}, {"apps/api/deployment.yaml"})
    ids = [les["incident_id"] for _, les in hits]
    assert ids[0] == same and unrelated not in ids and elsewhere not in ids
    assert other_wl not in ids  # one shared symptom (2) is below the bar on its own
    assert mem.recall("demo", "api", {"OOMKilled"}, exclude=same) == [] or same not in [
        les["incident_id"] for _, les in mem.recall("demo", "api", {"OOMKilled"}, exclude=same)]


def test_evidence_lists_past_incidents_and_team_rules_and_forget_drops_a_rule():
    store = Store(":memory:")
    mem = Memory(store)
    mem.record(finished(store))
    rid = mem.add_rule("never scale redis above 1 replica", "rani")
    text, ids = mem.evidence("demo", "api", {"OOMKilled"}, {"apps/api/deployment.yaml"})
    assert "## Seen before" in text and "What fixed it: api: restore memory (PR #10)" in text and ids == [1]
    assert "## Team rules" in text and f"[{rid}] never scale redis above 1 replica (rani)" in text
    assert mem.forget_rule(rid) and not mem.forget_rule(rid)
    assert "Team rules" not in mem.evidence("demo", "api", {"OOMKilled"})[0]


async def test_devon_recalls_the_last_incident_and_learns_rules_from_rejections(make):
    llm = FakeLLM()
    m, store, host, notifier = make(llm=llm)
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.reject(1, "bob", "memory must stay under 1Gi on this node pool")
    await wait_state(store, 1, {"INVESTIGATING", "FIX_PROPOSED", "AWAITING_APPROVAL"})
    await asyncio.sleep(0.1)
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    team_rules = llm.feedback[-1].split("## Team rules", 1)[1]                       # a standing rule now, not
    assert "memory must stay under 1Gi on this node pool" in team_rules                 # only this retry's feedback
    assert "memory must stay under 1Gi" in m.rules_text() and "(bob)" in m.rules_text()
    await m.approve(1, "alice")
    await wait_state(store, 1, {"RESOLVED"})
    await asyncio.sleep(0.05)
    assert Memory(store).lessons()[0]["incident_id"] == 1
    # The same problem again: the pack now carries what happened last time, and the card says so.
    await m.on_signal(sig())
    await wait_state(store, 2, {"AWAITING_APPROVAL"})
    assert "## Seen before" in llm.feedback[-1] and "#1 api" in llm.feedback[-1]
    assert store.get(2)["diagnosis"]["recalled"] == [1]
    assert "🧠" in (await m.remember("keep api replicas at 2", "alice"))
    assert "keep api replicas at 2" in m.rules_text()


def test_incidents_from_before_memory_existed_are_backfilled_once():
    store = Store(":memory:")
    finished(store)
    finished(store, "redis", state="ESCALATED", files=("apps/redis/service.yaml",))
    mem = Memory(store)
    assert mem.backfill() == 2 and mem.backfill() == 0


def test_explain_shows_what_the_model_was_given_even_after_a_rule_is_dropped():
    from agent.memory import explain
    store = Store(":memory:")
    memory = Memory(store)
    old = store.create("demo/api", "demo", "api", "critical", "api OOMKilled")
    store.update(old, diagnosis={"root_cause": "limit too low", "fix_class": "resources"}, fix={"title": "restore the limit"})
    store.transition(old, "RESOLVED")
    memory.record(old)
    rule = memory.add_rule("never scale redis above 1 replica", "rani")
    new = store.create("demo/api", "demo", "api", "critical", "api OOMKilled again")
    assert explain(store, store.get(new)) is None                       # nothing was recalled yet

    text, _ = memory.evidence("demo", "api", set())
    store.update(new, diagnosis={"recalled": [old, 999]})
    store.add_step(new, "memory", f"recalled #{old}", text)
    memory.forget_rule(rule)

    why = explain(store, store.get(new))
    assert [les["incident_id"] for les in why["lessons"]] == [old] and why["lessons"][0]["worked"].startswith("restore the limit")
    assert why["rules"] == ["never scale redis above 1 replica (rani)"]
