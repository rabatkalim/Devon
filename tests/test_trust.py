"""Trust mode: which fixes are applied without a human, and why the others are not."""

import asyncio

import pytest

from agent.complexity import Assessment
from agent.config import Settings
from agent.gate.validate import GateResult, blast_radius
from agent.notify.base import approval_card
from agent.trust import AUTO_APPROVER, NO_CHANGE, action_approval_reason, approval_reason
from tests.test_manager import DIAG, FakeGate, FakeLLM, FakeVerifier, make, sig, wait_state  # noqa: F401  (make is a fixture)

SIMPLE = {"risk": "low", "confidence": 0.9, "assessment": {"level": "simple", "reason": "one rollback"}}
GATE = {"passed": True, "checks": [], "blast_radius": ["rolling restart of Deployment/api (2 pods)"]}


def sim(**kw):
    return {**GATE, "checks": [{"name": "simulation", "ok": True, "reproduced": True, "fixed": True, **kw}]}


def reason(live="trust", inc=None, confidence=0.9, risk="low", gate=GATE, auto=0):
    s = Settings(_env_file=None, trust_min_confidence=0.85, trust_max_auto_per_hour=3)
    return approval_reason(s, live, inc or {}, {"confidence": confidence}, {**SIMPLE, "risk": risk}, gate, auto)


@pytest.mark.parametrize("kw", [{}, {"confidence": 0.85}, {"auto": 2}, {"gate": sim()}])
def test_qualifying_fix_needs_no_human(kw):
    assert reason(**kw) is None


@pytest.mark.parametrize("kw, expected", [
    ({"live": "notrust"}, "switched off"),
    ({"inc": {"reject_reason": "no"}}, "rejected"),
    ({"gate": {**GATE, "passed": False}}, "gate"),
    ({"gate": sim(ok=False)}, "simulation"),
    ({"gate": sim(reproduced=False)}, "simulation"),
    ({"gate": sim(fixed=None)}, "simulation"),
    ({"gate": {**GATE, "blast_radius": []}}, "unknown"),
    ({"gate": {**GATE, "blast_radius": ["delete Service/api"]}}, "deletes"),
    ({"risk": "medium"}, "risk is medium"),
    ({"risk": None}, "risk is unknown"),
    ({"confidence": 0.84}, "confidence 0.84"),
    ({"confidence": None}, "confidence is missing"),
    ({"confidence": "nan"}, "confidence is missing or invalid"),
    ({"auto": 3}, "limit of 3"),
])
def test_everything_else_needs_a_human(kw, expected):
    assert expected in reason(**kw)


def test_a_fix_that_changes_nothing_needs_a_human():
    assert "changes no live object" in reason(gate={**GATE, "blast_radius": [NO_CHANGE]})
    assert blast_radius("", "") == [NO_CHANGE]  # the gate's wording and trust.py's must stay the same


@pytest.mark.parametrize("kw, expected", [
    ({}, None),
    ({"live": "notrust"}, "switched off"),
    ({"inc": {"reject_reason": "no"}}, "rejected"),
    ({"confidence": 0.84}, "confidence 0.84"),
    ({"confidence": "nan"}, "confidence is missing or invalid"),
    ({"auto": 3}, "limit of 3"),
])
def test_cluster_action_trust_rule(kw, expected):
    s = Settings(_env_file=None, trust_min_confidence=0.85, trust_max_auto_per_hour=3)
    why = action_approval_reason(s, kw.get("live", "trust"), {"fix": SIMPLE, **kw.get("inc", {})},
                                 {"confidence": kw.get("confidence", 0.9)},
                                 kw.get("auto", 0))
    assert why is None if expected is None else expected in why


class BlastGate(FakeGate):
    async def run(self, repo_dir, old, new, **kw):
        r = GateResult(blast_radius=list(GATE["blast_radius"]), scope=Assessment("simple", "one Deployment"))
        r.add("allowlist", True, "ok")
        return r


async def test_trust_applies_without_approval(make):  # noqa: F811
    m, store, host, notifier = make(gate=BlastGate())
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"RESOLVED", "ESCALATED", "AWAITING_APPROVAL"})
    assert inc["state"] == "RESOLVED" and inc["approver"] == AUTO_APPROVER
    assert host.merged == [7] and host.head_sha == "branchsha" and notifier.approvals == []
    tr = store.transitions(1)
    assert "AWAITING_APPROVAL" not in [t["to_state"] for t in tr]
    assert any("automatically" in t["note"] for t in tr if t["to_state"] == "APPLYING")
    assert len(host.comments) == 1 and "without human approval" in host.comments[0][1]
    assert "applied automatically in Trust mode, without human approval" in m.postmortem_markdown(1)


async def test_notrust_still_asks(make):  # noqa: F811
    m, store, host, notifier = make(gate=BlastGate())
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"AWAITING_APPROVAL", "RESOLVED"})
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and inc["trust_reason"] is None


async def test_fallback_asks_and_the_card_says_why(make):  # noqa: F811
    m, store, host, notifier = make(llm=FakeLLM(diag={**DIAG, "confidence": 0.8}), gate=BlastGate())
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"AWAITING_APPROVAL", "RESOLVED"})
    assert host.merged == [] and "confidence 0.8 is below 0.85" in approval_card(inc)
    await m.approve(1, "alice")
    assert (await wait_state(store, 1, {"RESOLVED"}))["approver"] == "alice"
    assert host.comments == []
    assert "approved by alice (Trust mode, not applied automatically: diagnosis confidence 0.8" in m.postmortem_markdown(1)


async def test_notrust_postmortem_names_the_approver(make):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())
    await m.on_signal(sig())
    await wait_state(store, 1, {"AWAITING_APPROVAL"})
    await m.approve(1, "alice")
    await wait_state(store, 1, {"RESOLVED"})
    md = m.postmortem_markdown(1)
    assert "approved by alice," in md and "Trust" not in md and host.comments == []


async def test_failed_pr_comment_does_not_block_the_fix(make):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())

    async def broken(n, body): raise RuntimeError("GitHub down")
    host.comment = broken
    m.mode = "trust"
    await m.on_signal(sig())
    assert (await wait_state(store, 1, {"RESOLVED", "ESCALATED"}))["state"] == "RESOLVED"


async def test_switching_off_stops_an_incident_in_progress(make):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())
    open_pr = host.open_pr

    async def switch_off_then_open(*a):
        m.mode = "notrust"
        return await open_pr(*a)
    host.open_pr = switch_off_then_open
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, {"AWAITING_APPROVAL", "RESOLVED"})
    assert host.merged == [] and "switched off" in inc["trust_reason"]


async def test_notrust_takes_effect_on_the_next_incident(make):  # noqa: F811
    m, store, host, notifier = make(gate=BlastGate())
    m.mode = "trust"
    await m.on_signal(sig("api"))
    assert (await wait_state(store, 1, {"AWAITING_APPROVAL", "RESOLVED", "ESCALATED"}))["state"] == "RESOLVED" and host.merged == [7]
    m.mode = "notrust"  # what /notrust does
    await m.on_signal(sig("redis"))
    inc = await wait_state(store, 2, {"AWAITING_APPROVAL", "RESOLVED", "ESCALATED"})
    assert inc["state"] == "AWAITING_APPROVAL" and inc["mode"] == "notrust" and notifier.approvals == [2]
    assert host.merged == [7]


async def test_parallel_incidents_respect_the_hourly_limit(make):  # noqa: F811
    m, store, host, _ = make(gate=BlastGate())
    m.mode, m.s.trust_max_auto_per_hour = "trust", 1
    await asyncio.gather(*(m.on_signal(sig(w)) for w in ("api", "redis", "frontend")))
    states = [(await wait_state(store, i, {"AWAITING_APPROVAL", "RESOLVED"}))["state"] for i in (1, 2, 3)]
    assert sorted(states) == ["AWAITING_APPROVAL", "AWAITING_APPROVAL", "RESOLVED"] and len(host.merged) == 1


async def test_failed_auto_fix_is_rolled_back(make):  # noqa: F811
    m, store, *_ = make(gate=BlastGate(), verifier=FakeVerifier(ok=False))
    m.mode = "trust"
    await m.on_signal(sig())
    await wait_state(store, 1, {"ESCALATED"})
    assert [t["to_state"] for t in store.transitions(1)][-2:] == ["ROLLED_BACK", "ESCALATED"]


@pytest.mark.parametrize("mode, expected", [
    ("trust", "applied automatically if it qualifies"),
    ("notrust", "Opened by devon/demo. Approve or reject in Telegram."),
])
async def test_pr_body_does_not_ask_for_approval_it_may_not_need(make, mode, expected):  # noqa: F811
    m, store, host, notifier = make(gate=BlastGate())
    m.mode = mode
    bodies = []
    async def open_pr(branch, title, body): bodies.append(body); return 7, "https://example/pr/7"
    host.open_pr = open_pr
    await m.on_signal(sig())
    await wait_state(store, 1, {"RESOLVED", "ESCALATED", "AWAITING_APPROVAL"})
    assert expected in bodies[0]
