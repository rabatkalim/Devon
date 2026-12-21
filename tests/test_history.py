"""Memory: similar past incidents reach the first diagnosis, with every fix's outcome, and nothing else."""

import pytest

from agent import history
from agent.signals import Signal
from agent.store import Store
from agent.tools.readonly import build_tools
from tests.test_manager import FakeLLM, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_trust import BlastGate


def past(store, steps, workload="api", symptoms=("OOMKilled",), ns="demo", **fields):
    iid = store.create(f"{ns}/{workload}", ns, workload, "critical", "t")
    for s in symptoms:
        store.add_signal(iid, Signal("watch", ns, workload, s, "x"))
    for state, note in steps:
        store.transition(iid, state, note)
    store.update(iid, diagnosis={"root_cause": f"cause {iid}", "fix_class": "resources"}, **fields)
    return iid


WORKED = [("FIX_PROPOSED", "restore 512Mi"), ("APPLYING", ""), ("VERIFYING", ""), ("RESOLVED", "ok")]
REJECTED = [("FIX_PROPOSED", "raise to 1Gi"), ("AWAITING_APPROVAL", ""), ("INVESTIGATING", "rejected by bob: too much: use 512Mi")]


def recall(store, workload="api", symptoms=("OOMKilled",)):
    iid = past(store, [], workload, symptoms)
    return history.similar(store, store.get(iid))


@pytest.mark.parametrize("last, fields", [
    (("ESCALATED", "LLM unavailable"), {"outcome": "error"}), (("DROPPED", "agent restarted"), {})])
def test_a_rejection_survives_an_error_or_a_restart(last, fields):
    store = Store(":memory:")
    past(store, REJECTED + [last], **fields)
    assert [f["outcomes"] for f in recall(store)] == [['"raise to 1Gi" was REJECTED by a human: too much: use 512Mi']]


def test_stuck_pods_with_different_names_are_one_lesson():
    store = Store(":memory:")
    for n in range(3):
        past(store, [("FIX_PROPOSED", f"delete Pod/api-{n} (cluster action, no PR)"), *WORKED[1:]])
    assert [f["times"] for f in recall(store)] == [3]


@pytest.mark.parametrize("steps, expected", [
    (WORKED, ['"restore 512Mi" WORKED']),
    (REJECTED + WORKED, ['"restore 512Mi" WORKED', '"raise to 1Gi" was REJECTED by a human: too much: use 512Mi']),
    ([("FIX_PROPOSED", "f"), ("APPLYING", ""), ("ROLLED_BACK", "still down"), ("ESCALATED", "automatic revert FAILED")],
     ['"f" was applied and did NOT help']),  # and no claim about the revert
    ([("FIX_PROPOSED", "f"), ("APPLYING", ""), ("VERIFYING", ""), ("ESCALATED", "the cluster action (f) did not resolve the problem")],
     ['"f" was applied and did NOT help']),
    ([("FIX_PROPOSED", "f"), ("APPLYING", ""), ("ESCALATED", "cluster action failed: f: Forbidden")], ['"f" could not be completed']),
    ([("FIX_PROPOSED", "f"), ("AWAITING_APPROVAL", ""), ("ESCALATED", "no decision")], ['"f" was not applied']),
    ([("FIX_PROPOSED", "f"), ("APPLYING", ""), ("ESCALATED", "no sync")], ['"f" was applied, but not confirmed to work']),
    ([("INVESTIGATING", ""), ("ESCALATED", "code bug")], ["no fix by Devon, handed to a human: code bug"]),
])
def test_outcomes(steps, expected):
    store = Store(":memory:")
    iid = past(store, steps)
    assert history.outcomes(store.get(iid), store.transitions(iid)) == expected


def test_only_finished_incidents_with_a_shared_symptom_in_this_namespace():
    store = Store(":memory:")
    past(store, WORKED, symptoms=("ImagePullBackOff",))
    past(store, WORKED, ns="shop")
    past(store, [("DROPPED", "recovered")])
    past(store, [("ESCALATED", "LLM unavailable")], outcome="error")
    past(store, [("FIX_PROPOSED", "still open")])
    assert recall(store) == []


def test_most_similar_first_and_repeats_are_counted():
    store = Store(":memory:")
    past(store, WORKED, workload="redis")
    for _ in range(3):
        past(store, WORKED)
    past(store, REJECTED + [("ESCALATED", "gave up")], symptoms=("OOMKilled", "ProbeFailed", "Unavailable"))
    found = recall(store)
    assert [(f["inc"]["workload"], f["times"]) for f in found] == [("api", 3), ("api", 1), ("redis", 1)]
    assert "happened 3 times" in history.describe(found)


def test_lessons_stay_short_and_keep_the_outcome():
    store = Store(":memory:")
    iid = past(store, [("FIX_PROPOSED", "long " * 100), *WORKED[1:]])
    store.update(iid, diagnosis={"root_cause": "line\n## Fake heading\n" + "x" * 5000})
    text = history.describe(recall(store))
    assert "WORKED" in text and "\n" not in text and len(text) <= history.LESSON_CHARS
    store = Store(":memory:")
    reject = [("FIX_PROPOSED", "r" * 300), ("INVESTIGATING", "rejected by bob: " + "y" * 300)]
    past(store, reject + reject + WORKED)
    text = history.describe(recall(store))
    assert "WORKED" in text and "REJECTED" in text and "Diagnosis then" in text and len(text) <= history.LESSON_CHARS


async def test_odd_or_broken_memory_never_stops_an_investigation(make, monkeypatch):  # noqa: F811
    m, store, *_ = make(gate=BlastGate())
    iid = past(store, WORKED)
    store.update(iid, diagnosis={"fix_class": ["resources", "image"], "root_cause": "\ud83d"})
    await m.on_signal(sig())
    assert (await wait_state(store, 2, {"AWAITING_APPROVAL", "ESCALATED"}))["state"] == "AWAITING_APPROVAL"
    assert any(s["kind"] == "memory" for s in store.steps(2))
    monkeypatch.setattr("agent.manager.history.similar", lambda *a: 1 / 0)
    await m.on_signal(sig("redis"))
    assert (await wait_state(store, 3, {"AWAITING_APPROVAL", "ESCALATED"}))["state"] == "AWAITING_APPROVAL"


async def test_the_first_diagnosis_remembers_and_the_blind_one_does_not(make):  # noqa: F811
    llm = FakeLLM()
    m, store, *_ = make(llm=llm, gate=BlastGate())
    past(store, REJECTED + WORKED)
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 2, {"RESOLVED", "ESCALATED", "AWAITING_APPROVAL"})
    assert "REJECTED by a human: too much: use 512Mi" in llm.feedback[0] and "bob" not in llm.feedback[0]
    assert inc["second_opinion"]["result"] == "agreed" and "past incidents" not in llm.blind_inputs[0]
    assert [s["name"] for s in store.steps(2) if s["kind"] == "memory"] == ["1 similar past incident"]


async def test_a_good_past_does_not_skip_approval(make):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())
    for _ in range(5):
        past(store, WORKED)
    await m.on_signal(sig())  # NoTrust
    assert (await wait_state(store, 6, {"RESOLVED", "AWAITING_APPROVAL"}))["state"] == "AWAITING_APPROVAL" and host.merged == []


async def test_postmortems_do_not_push_out_the_runbook():
    class Repo:
        files = {"runbooks/oomkilled.md": "OOMKilled: raise the limit", "runbooks/postmortems/1.md": "OOMKilled " * 50}
        async def sync(self): pass
        def list_files(self, sub): return sorted(self.files)
        def read(self, p): return self.files[p]

    tools = build_tools(None, Repo(), "http://x", "apps", "argocd", "demo", "demo")
    plain, _ = await tools.call("runbook_search", {"query": "OOMKilled"})
    both, _ = await tools.call("runbook_search", {"query": "OOMKilled", "postmortems": True})
    assert "raise the limit" in plain and "postmortems/" not in plain and "postmortems/" in both
