"""The commit the model blames is checked against git, and a failed check is shown and never auto-applied."""

import re
import time
from pathlib import Path

import pytest

from agent.gitrepo import GitError
from agent.memory import CAUSE_WORDS, Memory, explain
from agent.notify.base import approval_card
from agent.store import Store
from agent.trust import AUTO_APPROVER
from tests.test_action_path import STOP
from tests.test_manager import DIAG, make, sig, wait_state  # noqa: F401  (make is a fixture)
from tests.test_memory import finished
from tests.test_reliability import remote, repo_for, sh  # noqa: F401  (remote is a fixture)
from tests.test_trust import BlastGate

HTML = (Path(__file__).resolve().parent.parent / "scoreboard" / "index.html").read_text()
FAILED = {"status": "failed", "detail": "commit abc1234 is not in the deployed history"}


async def test_facts_come_from_the_deployed_history(tmp_path, remote):  # noqa: F811
    origin, seed = remote
    repo, now = repo_for(tmp_path, origin), time.time()
    first = await repo.sync()

    async def status(sha, files=("apps/a.yaml",), at=now, base=first):
        r = await repo.check_suspect(base, sha, files, at)
        return r and (r["status"], r["detail"])

    assert (await status(first[:7]))[0] == "passed"  # the very first commit has no parent
    assert "not in the deployed history" in (await status("deadbeef"))[1]
    assert "after the problem started" in (await status(first[:7], at=now - 3600))[1]
    assert "none of this service's files" in (await status(first[:7], files=("apps/b.yaml",)))[1]
    for bad in ("HEAD", "--help", 1234567, "abc"):
        assert "not a valid commit id" in (await status(bad))[1]
    for nothing in (None, "", "null", "None", "n/a"):
        assert await status(nothing) is None

    # On an unmerged branch it isn't live; once merged, the merge commit counts as what it brought in.
    sh(seed, "checkout", "-q", "-b", "dev")
    (seed / "apps/a.yaml").write_text("v: 2\n")
    sh(seed, "commit", "-qam", "change")
    dev = sh(seed, "rev-parse", "HEAD")
    sh(seed, "push", "-q", "origin", "dev")
    await repo.git("fetch", "-q", "origin", "dev")
    assert "not in the deployed history" in (await status(dev))[1]
    sh(seed, "checkout", "-q", "-B", "main", first)
    sh(seed, "merge", "-q", "--no-ff", "-m", "merge", "dev")
    sh(seed, "push", "-q", "origin", "main")
    merged = await repo.sync()
    assert (await status(merged, base=merged, at=now + 5))[0] == (await status(dev, base=merged, at=now + 5))[0] == "passed"


async def test_git_trouble_is_unknown_not_a_verdict(tmp_path, remote):  # noqa: F811
    origin, _ = remote
    repo = repo_for(tmp_path, origin)
    base = await repo.sync()

    async def broken(*a, **k): raise GitError("locked")
    repo.git = broken
    assert (await repo.check_suspect(base, base[:7], ["apps/a.yaml"], time.time()))["status"] == "unknown"


@pytest.mark.parametrize("status", ["failed", "unknown"])
async def test_an_unproven_commit_reaches_a_human_with_a_warning(make, status):  # noqa: F811
    m, store, host, notifier = make(gate=BlastGate())

    async def check(*a): return {**FAILED, "status": status}
    m.repo.check_suspect, m.mode = check, "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "AWAITING_APPROVAL" and host.merged == [] and notifier.approvals == [1]
    assert "blamed commit" in inc["trust_reason"]
    for text in (approval_card(inc), m._pr_body(1, inc["diagnosis"], inc["fix"], {}), m.postmortem_markdown(1)):
        assert f"Commit check {status}" in text and FAILED["detail"] in text


async def test_a_passed_check_changes_nothing(make):  # noqa: F811
    m, store, *_ = make(gate=BlastGate())
    m.mode = "trust"
    await m.on_signal(sig())
    inc = await wait_state(store, 1, STOP)
    assert inc["state"] == "RESOLVED" and inc["approver"] == AUTO_APPROVER
    assert "Commit check" not in approval_card(inc) + m.postmortem_markdown(1)
    assert [s["name"] for s in store.steps(1) if s["kind"] == "commit_check"] == ["passed"]


def lesson(*states, **extra):
    store = Store(":memory:")
    iid = store.create("k", "demo", "api", "critical", "t")
    store.update(iid, diagnosis={**DIAG, **extra}, fix={"title": "f"})
    for s in states:
        store.transition(iid, s, "note")
    return Memory(store).record(iid)["cause_status"]


def test_a_cause_is_confirmed_only_by_a_fix_that_worked():
    assert lesson("APPLYING", "VERIFYING", "RESOLVED") == "confirmed"
    assert lesson("APPLYING", "VERIFYING", "RESOLVED", commit_check=FAILED) == "unconfirmed"
    assert lesson("APPLYING", "VERIFYING", "ROLLED_BACK", "ESCALATED") == "disproved"
    assert lesson("APPLYING", "VERIFYING", "ESCALATED") == "disproved"  # a cluster action has nothing to revert
    assert lesson("APPLYING", "ESCALATED") == "unconfirmed"             # never went live
    assert lesson("INVESTIGATING", "ESCALATED") == "unconfirmed"


def test_the_model_and_the_page_see_the_label():
    store = Store(":memory:")
    mem = Memory(store)
    mem.record(finished(store))
    mem.record(finished(store, state="ESCALATED"))
    text, ids = mem.evidence("demo", "api", {"OOMKilled"})
    assert "Cause (confirmed): api limit" in text and "Suspected cause (unconfirmed): api limit" in text
    new = store.create("n", "demo", "api", "critical", "again")
    store.update(new, diagnosis={"recalled": ids})
    store.add_step(new, "memory", "recalled", text)
    assert {les["cause_status"] for les in explain(store, store.get(new))["lessons"]} == {"confirmed", "unconfirmed"}


def test_lessons_from_before_labels_get_one():
    store = Store(":memory:")
    mem = Memory(store)
    mem.record(finished(store))
    mem.record(finished(store, state="ESCALATED"))
    store._x("ALTER TABLE lessons DROP COLUMN cause_status")
    assert {(les["outcome"], les["cause_status"]) for les in Memory(store).lessons()} == {
        ("resolved", "confirmed"), ("escalated", "unconfirmed")}


def test_the_web_page_has_words_for_every_label():
    words = re.search(r"const COMMIT = \{(.*)\};", HTML)[1]
    assert set(re.findall(r"(\w+): \[", words)) == {"passed", "failed", "unknown"}
    assert set(re.findall(r"(\w+): \"", re.search(r"const LESSON_CAUSE = \{(.*)\};", HTML)[1])) == set(CAUSE_WORDS)
