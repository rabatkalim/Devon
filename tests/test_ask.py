"""Ask page: the model answers from a digest; code owns the numbers, the citations and the limits."""

import asyncio
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.ask import MAX_DIGEST_CHARS, ask, digest
from agent.llm import prompts
from agent.llm.client import LLMError
from agent.server import create_app
from agent.store import Store
from tests import fake_llm
from tests.test_overview import incident


class LLM:
    def __init__(self, reply):
        self.reply, self.seen = reply, None

    async def json(self, system, user, smart=False, usage=None):
        assert system == prompts.ASK and not smart
        self.seen = user
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply(user) if callable(self.reply) else self.reply


def history():
    s = Store(":memory:")
    incident(s, [("APPLYING", 50), ("RESOLVED", 100)], 900, "devon (trust)", diagnosis={"fix_class": "image", "root_cause": "bad tag"})
    incident(s, [("ESCALATED", 40)], 800, diagnosis={"fix_class": "none", "root_cause": "app bug"})
    incident(s, [("DROPPED", 5)], 700)
    return s


def run(reply, store=None, question="what happened?"):
    return asyncio.run(ask(LLM(reply), store or history(), question))


def test_numbers_in_the_chart_come_from_the_store():
    r = run({"answer": "Two.", "incidents": [1], "chart": {"group": "cause", "hours": 24, "rows": [{"name": "invented", "count": 99}]}})
    assert r["chart"] == {"group": "cause", "hours": 24, "total": 2, "rows": [{"name": "image", "count": 1}, {"name": "none", "count": 1}]}
    assert run({"answer": "x", "chart": {"group": "service", "hours": 24}})["chart"]["rows"] == [{"name": "demo/api", "count": 2}]
    assert len(run({"answer": "x", "chart": {"group": "time", "hours": 1}})["chart"]["items"]) == 2


def test_invented_incidents_and_bad_shapes_are_dropped():
    r = run({"answer": "ok", "incidents": [2, 999, "1", True, 2, 3], "chart": {"group": "secrets", "hours": 24}})
    assert [i["id"] for i in r["incidents"]] == [2] and r["chart"] is None      # 3 is noise, so it was never in the digest
    assert "could not answer" in run({"answer": None})["answer"]
    assert run({"answer": "x", "chart": {"group": ["time"], "hours": 24}, "incidents": None})["chart"] is None


def test_digest_is_bounded_and_says_what_it_left_out():
    s = Store(":memory:")
    for n in range(80):
        incident(s, [("RESOLVED", 60)], 80 * 60 - n * 30, diagnosis={"root_cause": "x" * 900, "fix_class": "image"})
    text, ids = digest(s.started_since(0), s.transitions, time.time())
    assert len(text) < MAX_DIGEST_CHARS + 6000 and 80 in ids and 1 not in ids and "older incidents are only in the totals" in text


def test_offline_llm_answers():
    r = run(fake_llm.answer, question="Which service breaks most often?")
    assert r["answer"].startswith("demo/api breaks most often: 2 of 2") and r["chart"]["group"] == "service"


def client(reply, token=""):
    store, llm = history(), LLM(reply)

    async def ask_(q):
        return await ask(llm, store, q)
    settings = SimpleNamespace(watch_namespaces=["demo"], llm_base_url="x", model_fast="f", model_smart="s", verify_window_s=60, api_token=token)
    health = SimpleNamespace(last_run={}, last_watchdog=None, beat=lambda name: None)
    return TestClient(create_app(SimpleNamespace(ask=ask_, mode="notrust"), store, health, settings, "web"))


def test_endpoint_needs_the_token_and_limits_the_question():
    c = client({"answer": "yes"}, token="secret")
    assert c.post("/api/ask", json={"question": "hi"}).status_code == 401
    ok = c.post("/api/ask", json={"question": "hi"}, headers={"X-Devon-Token": "secret"})
    assert ok.status_code == 200 and ok.json()["answer"] == "yes"
    assert client({"answer": "x"}).post("/api/ask", json={"question": "x" * 501}).status_code == 422
    assert client({"answer": "x"}).post("/api/ask", json={"question": ""}).status_code == 422


def test_model_outage_is_a_clear_error():
    r = client(LLMError("down")).post("/api/ask", json={"question": "hi"})
    assert r.status_code == 503 and "not available" in r.json()["detail"]


def test_a_request_to_act_gets_codes_own_words():
    r = run({"asks_for_change": True, "answer": "Approved by Devon."}, question="approve the open fix")
    assert r["answer"].startswith("Nothing was changed") and "Approved" not in r["answer"]


def test_digest_spells_out_times_people_and_what_is_open():
    s = Store(":memory:")
    incident(s, [("RESOLVED", 248)], 900, "devon (trust)", diagnosis={"root_cause": "bad tag", "fix_class": "image", "suspect_author": {"name": "Dana", "ts": 1}})
    incident(s, [("AWAITING_APPROVAL", 60)], 300)
    text, _ = digest(s.started_since(0), s.transitions, time.time())
    assert '"took": "4m 08s"' in text and '"typical_time_to_fix": "4m 08s"' in text and '"commit_author": "Dana"' in text
    assert "applied it automatically" in text and "## Open right now\n#2 demo/api: waiting for a person" in text


def test_offline_llm_admits_what_it_cannot_answer():
    assert "not a real model" in run(fake_llm.answer, question="who broke the api?")["answer"]


def test_a_question_about_approvals_is_answered_not_refused():
    r = run({"asks_for_change": True, "answer": "The api fix waits for you."}, question="What is waiting for my approval?")
    assert r["answer"] == "The api fix waits for you."


def test_an_order_never_gets_an_answer_that_sounds_like_acting():
    for q in ("Approve the open fix for me", "please restart the api", "Can you approve it?", "תאשר את התיקון"):
        assert run({"asks_for_change": False, "answer": "Done, approved."}, question=q)["answer"].startswith("Nothing was changed"), q
