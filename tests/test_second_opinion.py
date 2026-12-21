"""The blind second opinion: asked only when Trust would act alone, and it can only stop a fix."""

import asyncio
import re
from pathlib import Path

import pytest

from agent.llm import prompts
from agent.llm.client import LLMError
from agent.notify.base import approval_card
from agent.second_opinion import disagreement
from agent.trust import AUTO_APPROVER
from tests.test_action_path import STOP, WEDGE, setup  # noqa: F401  (setup is a fixture)
from tests.test_actions import pod
from tests.test_manager import DIAG, FakeLLM, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_trust import BlastGate

SAME = {"suspect_commit": "abc1234", "fix_class": "resources"}
POD = [{"name": "api-1"}]


@pytest.mark.parametrize("opinion, steps, expected", [
    (SAME, None, None),
    ({**SAME, "suspect_commit": "abc1234def"}, None, None),  # the same commit, longer sha
    ({**SAME, "suspect_commit": "fff9999"}, None, "different commit"),
    ({**SAME, "suspect_commit": None}, None, "different commit"),
    ({**SAME, "suspect_commit": "a"}, None, "different commit"),  # too short to identify a commit
    ({**SAME, "suspect_commit": ""}, None, "different commit"),
    ({**SAME, "suspect_commit": 1234567}, None, "different commit"),
    ({**SAME, "fix_class": "probe"}, None, "different type of fix"),
    ({}, None, "different commit"),
    ({"fix_class": "none", "stuck_pod": "api-1"}, POD, None),
    ({"fix_class": "none", "stuck_pod": "api-2"}, POD, "different stuck pod"),
    ({"fix_class": "none", "stuck_pod": None}, POD, "different stuck pod"),
    ({"fix_class": "image", "stuck_pod": "api-1"}, POD, "not a cluster action"),
    ({**SAME, "stuck_pod": "api-1"}, POD, "blames commit"),
])
def test_disagreement(opinion, steps, expected):
    why = disagreement(DIAG, opinion, steps)
    assert why is None if expected is None else expected in why


async def run(m, store):
    await m.on_signal(sig())
    return await wait_state(store, 1, STOP)


async def test_agreement_lets_trust_apply_and_the_call_is_blind(make):  # noqa: F811
    llm = FakeLLM()
    m, store, host, _ = make(llm=llm, gate=BlastGate())
    m.mode = "trust"
    inc = await run(m, store)
    assert inc["state"] == "RESOLVED" and inc["approver"] == AUTO_APPROVER and host.merged == [7]
    assert inc["second_opinion"]["result"] == "agreed"
    # Exactly the evidence the first call got, and nothing the first call said.
    assert llm.blind_inputs == llm.feedback
    assert DIAG["root_cause"] not in llm.blind_inputs[0] and DIAG["suspect_commit"] not in llm.blind_inputs[0]
    assert "second opinion" not in prompts.SECOND_OPINION and "confidence" not in prompts.SECOND_OPINION
    assert "second opinion agreed" in host.comments[0][1] and "second opinion agreed" in m.postmortem_markdown(1)


@pytest.mark.parametrize("opinion, result, expected", [
    ({"suspect_commit": "fff9999"}, "disagreed", "different commit"),
    ({"fix_class": "probe"}, "disagreed", "different type of fix"),
    (LLMError("rate limited"), "unavailable", "second opinion failed"),
])
async def test_anything_but_agreement_asks_a_human(make, opinion, result, expected):  # noqa: F811
    llm = FakeLLM()
    llm.opinion = opinion
    m, store, host, notifier = make(llm=llm, gate=BlastGate())
    m.mode = "trust"
    inc = await run(m, store)
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and notifier.approvals == [1]
    assert inc["second_opinion"]["result"] == result and expected in approval_card(inc)


async def test_not_asked_when_a_human_decides_anyway(make):  # noqa: F811
    async def no_proof(*args): return False  # makes the fix "moderate" (L2)

    for mode, simple in (("notrust", True), ("trust", False)):
        llm = FakeLLM()
        m, store, host, _ = make(llm=llm, gate=BlastGate())
        m.mode = mode
        if not simple:
            m.repo.restores_previous = no_proof
        inc = await run(m, store)
        assert inc["state"] == "AWAITING_APPROVAL" and llm.blind_inputs == [] and inc["second_opinion"] is None


async def test_can_be_switched_off(make):  # noqa: F811
    llm = FakeLLM()
    m, store, *_ = make(llm=llm, gate=BlastGate())
    m.mode, m.s.trust_second_opinion = "trust", False
    assert (await run(m, store))["state"] == "RESOLVED" and llm.blind_inputs == []
    assert "second opinion" not in m.postmortem_markdown(1)


async def test_trust_switched_off_during_the_call(make):  # noqa: F811
    class Slow(FakeLLM):
        async def json(self, *a, **k):
            m.mode = "notrust"
            return await super().json(*a, **k)

    m, store, host, _ = make(llm=Slow(), gate=BlastGate())
    m.mode = "trust"
    inc = await run(m, store)
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and "switched off" in inc["trust_reason"]


async def test_hourly_limit_holds_while_calls_overlap(make):  # noqa: F811
    class Slow(FakeLLM):
        async def json(self, *a, **k):
            await asyncio.sleep(0.05)
            return await super().json(*a, **k)

    m, store, host, _ = make(llm=Slow(), gate=BlastGate())
    m.mode, m.s.trust_max_auto_per_hour = "trust", 1
    await asyncio.gather(*(m.on_signal(sig(w)) for w in ("api", "redis", "frontend")))
    states = [(await wait_state(store, i, STOP))["state"] for i in (1, 2, 3)]
    assert sorted(states) == ["AWAITING_APPROVAL", "AWAITING_APPROVAL", "RESOLVED"] and len(host.merged) == 1


async def test_stuck_pod_needs_agreement_too(setup):  # noqa: F811
    m, store, _, _, llm = setup(mode="trust")
    llm.opinion = {"stuck_pod": "api-3"}
    inc = await run(m, store)
    assert inc["state"] == "AWAITING_APPROVAL" and m.actor.ran == [] and "different stuck pod" in inc["trust_reason"]


@pytest.mark.parametrize("text", ["null", "None", "n/a"])
async def test_null_written_as_text_is_not_a_commit(setup, text):  # noqa: F811
    m, store, _, _, llm = setup(mode="trust")
    llm.opinion = {"suspect_commit": text}
    assert (await run(m, store))["state"] == "RESOLVED" and m.actor.ran == ["api-1"]


async def test_broken_unicode_reaches_a_human(make):  # noqa: F811
    llm = FakeLLM()
    llm.opinion = {"suspect_commit": "\ud83d"}
    m, store, host, _ = make(llm=llm, gate=BlastGate())
    m.mode = "trust"
    assert (await run(m, store))["state"] == "AWAITING_APPROVAL" and host.merged == []


@pytest.mark.parametrize("changed, applied", [
    ([], True), (["apps/redis/deployment.yaml"], True),  # another workload doesn't matter
    (["apps/api/deployment.yaml"], False), (["apps/api/config.env"], False), (["apps/kustomization.yaml"], False),
    (RuntimeError("git down"), False),
])
async def test_manifests_changed_meanwhile(make, changed, applied):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())

    async def changed_since(base, path):
        if isinstance(changed, Exception):
            raise changed
        return changed
    m.repo.changed_since, m.mode = changed_since, "trust"
    inc = await run(m, store)
    assert bool(host.merged) == applied and inc["state"] == ("RESOLVED" if applied else "AWAITING_APPROVAL")
    assert applied or "manifests" in inc["trust_reason"]


async def test_asked_before_the_pr_is_open(make):  # noqa: F811
    class Look(FakeLLM):
        async def json(self, *a, **k):
            assert store.get(1)["pr_number"] is None
            return await super().json(*a, **k)

    m, store, *_ = make(llm=Look(), gate=BlastGate())
    m.mode = "trust"
    assert (await run(m, store))["state"] == "RESOLVED"


@pytest.mark.parametrize("opinion", [{}, {"stuck_pod": "api-3"}])  # agreeing or not
async def test_pod_gone_during_the_call_is_investigated_again(setup, opinion):  # noqa: F811
    m, store, _, notifier, llm = setup(mode="trust")
    llm.opinion, first = opinion, llm.json

    async def pod_goes(*a, **k):
        m.kube._pods = [pod("api-2"), pod("api-3")]
        return await first(*a, **k)
    llm.json = pod_goes
    await m.on_signal(sig())
    await wait_state(store, 1, {"ESCALATED"})
    assert m.actor.ran == [] and notifier.approvals == [] and "cluster changed" in llm.feedback[1]


async def test_pod_recovered_during_the_call_is_no_longer_simple(setup):  # noqa: F811
    m, store, _, _, llm = setup(mode="trust")
    first = llm.json

    async def recovers(*a, **k):
        m.kube._pods = [pod("api-1"), pod("api-2"), pod("api-3")]
        return await first(*a, **k)
    llm.json = recovers
    inc = await run(m, store)
    assert inc["state"] == "AWAITING_APPROVAL" and m.actor.ran == []
    assert inc["fix"]["assessment"]["level"] != "simple" and "Simple" not in approval_card(inc)


def test_the_web_page_has_words_for_every_result():
    """The page looks the result up by name, so a renamed result would silently disappear from it."""
    root = Path(__file__).resolve().parent.parent
    results = set(re.findall(r'"(agreed|disagreed|unavailable)"', (root / "agent" / "second_opinion.py").read_text()))
    words = re.search(r"const SECOND = \{(.*)\};", (root / "scoreboard" / "index.html").read_text())[1]
    assert results == {"agreed", "disagreed", "unavailable"} == set(re.findall(r"(\w+): \[", words))
