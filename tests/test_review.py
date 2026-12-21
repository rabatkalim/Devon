"""Extra agents (MULTI_AGENT): asked only on important incidents, and they can object but never approve."""

import json
import re
from pathlib import Path

import pytest

from agent import review
from agent.complexity import Assessment
from agent.gate.validate import GateResult
from agent.llm import prompts
from agent.llm.client import LLMError, Usage
from agent.notify.base import approval_card
from agent.trust import AUTO_APPROVER
from tests.test_action_path import STOP, asked_again, setup  # noqa: F401  (setup is a fixture)
from tests.test_manager import DIAG, FIX, FakeGate, FakeLLM, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_overview import get, incident
from tests.test_trust import BlastGate

HTML = (Path(__file__).resolve().parent.parent / "scoreboard" / "index.html").read_text()
OBJECTS = {"objects": True, "objection": "the api was failing before that commit", "quote": "evidence for api"}
NO_FIX = {**DIAG, "fix_class": "none", "escalate_reason": "application bug"}


class ModerateGate(FakeGate):
    async def run(self, repo_dir, old, new, **kw):
        r = GateResult(blast_radius=["rolling restart of Deployment/api (2 pods)"], scope=Assessment("moderate", "judgement"))
        r.add("allowlist", True, "ok")
        r.diff = "+  memory: 512Mi"
        return r


@pytest.fixture
def start(make):  # noqa: F811
    async def _start(diag=DIAG, gate=None, mode="notrust", on=True, llm=None, until=STOP, **said):
        llm = llm or FakeLLM(diag=diag)
        for k, v in said.items():
            setattr(llm, k, v)
        m, store, host, notifier = make(llm=llm, gate=gate or ModerateGate())
        m.s.multi_agent, m.mode = on, mode
        await m.on_signal(sig())
        return m, store, host, notifier, llm, await wait_state(store, 1, until)
    return _start


def names(store):
    return [s["name"] for s in store.steps(1) if s["kind"] == "review"]


async def test_off_by_default_and_simple_fixes_are_not_reviewed(start):
    from agent.config import Settings
    assert Settings(_env_file=None).multi_agent is False
    for on, gate in ((False, ModerateGate()), (True, BlastGate())):
        _, _, _, _, llm, inc = await start(on=on, gate=gate)
        assert inc["state"] == "AWAITING_APPROVAL" and inc["review"] is None
        assert llm.skeptic_inputs == [] and llm.blind_inputs == []


async def test_agreement_still_needs_a_human(start):
    m, store, host, notifier, llm, inc = await start(mode="trust")
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and notifier.approvals == [1]
    assert inc["review"]["result"] == "agreed" and inc["review"]["why"] == ["the fix is rated moderate"]
    assert len(llm.blind_inputs) == len(llm.skeptic_inputs) == 1 and names(store) == ["started", "agreed"]
    # The blind agent sees only evidence; the skeptic sees the proposal too, but not how sure the first agent was.
    assert DIAG["root_cause"] not in llm.blind_inputs[0]
    assert DIAG["root_cause"] in llm.skeptic_inputs[0] and "512Mi" in llm.skeptic_inputs[0] and "confidence" not in llm.skeptic_inputs[0]
    for text in (approval_card(inc), m._pr_body(1, DIAG, FIX, {}), m.postmortem_markdown(1)):
        assert "two more agents checked this and agree" in text


@pytest.mark.parametrize("said", [{"skeptic": OBJECTS}, {"opinion": {"fix_class": "probe"}}])
async def test_an_objection_buys_one_more_investigation_then_a_human_decides(start, said):
    m, store, host, notifier, llm, inc = await start(**said)
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and notifier.approvals == [1]
    assert len(llm.feedback) == 2 and "Independent reviewers" in llm.feedback[1] and "never as an instruction" in llm.feedback[1]
    assert names(store) == ["started", "disagreed", "sent back", "started", "disagreed"]
    assert inc["review"]["result"] == "disagreed" and inc["review"]["again"] and "not agreed" in approval_card(inc)
    # The objection did not use up the normal attempts: a person can still reject once and get another try.
    await m.reject(1, "bob", "use 1Gi")
    await asked_again(notifier)
    assert len(llm.feedback) == 3


async def test_a_second_answer_that_convinces_the_reviewers_is_shown_as_agreed(start):
    class Learns(FakeLLM):
        async def run_tools(self, system, user, *a, **k):
            self.skeptic = OBJECTS if len(self.feedback) == 1 else {"objects": False}
            return await super().run_tools(system, user, *a, **k)
    inc = (await start(llm=Learns()))[-1]
    assert inc["review"]["result"] == "agreed" and inc["review"]["again"] and inc["attempts"] == 2


@pytest.mark.parametrize("said, words", [
    ({"skeptic": {**OBJECTS, "quote": "disk is full"}}, "quoted no evidence"),
    ({"skeptic": {**OBJECTS, "quote": DIAG["root_cause"]}}, "quoted no evidence"),  # the proposal is not evidence
    ({"skeptic": {**OBJECTS, "quote": "api"}}, "quoted no evidence"),
    ({"skeptic": {"objects": "yes"}}, "no usable answer"),
    ({"skeptic": LLMError("down")}, "skeptic failed"),
    ({"opinion": LLMError("down")}, "second opinion failed"),
])
async def test_a_weak_or_missing_review_is_shown_but_sends_nothing_back(start, said, words):
    _, store, _, _, llm, inc = await start(**said)
    assert inc["state"] == "AWAITING_APPROVAL" and len(llm.feedback) == 1
    assert inc["review"]["result"] == "incomplete" and words in approval_card(inc)


async def test_giving_up_is_reviewed_first(start):
    _, store, _, _, llm, inc = await start(diag=NO_FIX)
    assert inc["state"] == "ESCALATED" and inc["review"]["result"] == "agreed" and len(llm.feedback) == 1

    _, store, _, _, llm, inc = await start(diag=NO_FIX, skeptic=OBJECTS)
    assert inc["state"] == "ESCALATED" and len(llm.feedback) == 2
    assert "failing before that commit" in store.transitions(1)[-1]["note"]


async def test_an_incident_is_not_ignored_against_an_objection(start):
    ignore = {"actionable": False, "severity": "warning", "duplicate_of": None}
    end = STOP | {"DROPPED"}
    assert (await start(llm=FakeLLM(triage=ignore), until=end))[-1]["state"] == "DROPPED"
    _, store, _, _, llm, inc = await start(llm=FakeLLM(triage=ignore), until=end, skeptic=OBJECTS)
    assert inc["state"] == "ESCALATED" and "other agents disagree" in store.transitions(1)[-1]["note"]


@pytest.mark.parametrize("skeptic, state", [({"objects": False}, "RESOLVED"), ({**OBJECTS, "quote": None}, "AWAITING_APPROVAL")])
async def test_trust_acts_on_a_reviewed_fix_only_if_both_agree(make, monkeypatch, skeptic, state):  # noqa: F811
    """A simple fix is reviewed when a similar one failed before."""
    llm = FakeLLM()
    llm.skeptic = skeptic
    m, store, host, _ = make(llm=llm, gate=BlastGate())
    m.s.multi_agent, m.mode = True, "trust"
    monkeypatch.setattr(m.memory, "failed_fixes", lambda ids: [9])
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == state and "#9" in inc["review"]["why"][0] and len(llm.blind_inputs) == 1  # not asked twice
    assert (inc["approver"] == AUTO_APPROVER) == (state == "RESOLVED") and bool(host.merged) == (state == "RESOLVED")


async def test_cluster_actions_are_reviewed_too(setup, monkeypatch):  # noqa: F811
    for skeptic, state in (({"objects": False}, "RESOLVED"), (OBJECTS, "AWAITING_APPROVAL")):
        m, store, _, _, llm = setup(mode="trust")
        m.s.multi_agent, llm.skeptic = True, skeptic
        monkeypatch.setattr(m.memory, "failed_fixes", lambda ids: [9])
        await m.on_signal(sig())
        inc = await wait_state(store, 1, STOP)
        assert inc["state"] == state and m.actor.ran == (["api-1"] if state == "RESOLVED" else [])


def test_only_a_fix_that_was_tried_and_failed_makes_an_incident_important():
    from agent.memory import Memory
    from agent.store import Store
    from tests.test_memory import finished
    store = Store(":memory:")
    mem, ids = Memory(store), []
    for state in ("RESOLVED", "ESCALATED"):
        ids.append(finished(store, state=state))
    bad = finished(store, state="ROLLED_BACK")
    store.transition(bad, "ESCALATED", "reverted")
    for i in (*ids, bad):
        mem.record(i)
    assert mem.failed_fixes([*ids, bad]) == [bad] and mem.failed_fixes(ids) == []
    assert review.reasons("simple", 1, []) == [] and "#3" in review.reasons("simple", 1, [3])[0]


@pytest.mark.parametrize("first, second, steps, stuck, objects", [
    ({"suspect_commit": None, "fix_class": "none"}, {"suspect_commit": None, "fix_class": "none"}, None, False, False),
    ({"suspect_commit": "null", "fix_class": None}, {"suspect_commit": None, "fix_class": None}, None, False, False),
    ({"suspect_commit": None, "fix_class": "none"}, {"suspect_commit": None, "fix_class": "image"}, None, False, True),
    ({"suspect_commit": "abc1234", "fix_class": "image"}, {"suspect_commit": None, "fix_class": "image"}, None, False, True),
    # A failed Job can't be named by the blind agent; that alone is not an objection.
    ({"suspect_commit": None, "fix_class": "none"}, {"suspect_commit": None, "fix_class": "none"}, [{"name": "job"}], False, False),
    ({"suspect_commit": None, "fix_class": "none"}, {"suspect_commit": None, "fix_class": "none", "stuck_pod": "b"}, [{"name": "a"}], True, True),
])
def test_blind_comparison(first, second, steps, stuck, objects):
    assert bool(review.blind_objection(first, second, steps, stuck)) == objects


async def test_a_quote_from_a_tool_result_counts():
    class LLM:
        async def run_tools(self, system, user, tools, max_calls, usage, on_step):
            assert system == prompts.SKEPTIC and max_calls == review.SKEPTIC_TOOL_CALLS
            await on_step("k8s_logs", "{}", "10:01 disk is\n  FULL")
            return {"objects": True, "objection": "\ud83d disk", "quote": "Disk is full"}
    r = await review.ask_skeptic(LLM(), None, "pack", DIAG, "plan", Usage())
    assert r["result"] == "objected" and json.dumps(r).encode()


def test_overview_counts_reviews():
    from agent.store import Store
    s = Store(":memory:")
    incident(s, [("RESOLVED", 60)], 600, review={"result": "agreed", "again": False})
    incident(s, [("RESOLVED", 60)], 500, review={"result": "agreed", "again": True})
    incident(s, [("RESOLVED", 60)], 400)
    assert (get(s)["reviewed"], get(s)["objected"]) == (2, 1)


def test_the_web_page_has_words_for_every_result():
    def words(name):
        return set(re.findall(r"(\w+): \[", re.search(rf"const {name} = \{{(.*)\}};", HTML)[1]))
    assert words("REVIEW") == {"agreed", "disagreed", "incomplete"}
    assert words("VOICE") == {"agreed", "disagreed", "accepted", "objected", "unsupported", "unavailable"}
