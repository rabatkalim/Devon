"""Numbers for the overview page: what broke in a period, what became of it, and what needs attention now."""

from __future__ import annotations

import time
from collections import Counter
from statistics import median

from agent.trust import AUTO_APPROVER

OUTCOME = {"RESOLVED": "fixed", "ESCALATED": "handed"}
MAX_ATTENTION = 20


def cause(inc: dict) -> str:
    diagnosis = inc.get("diagnosis")
    if not diagnosis:
        return "undiagnosed"
    kind = diagnosis.get("fix_class") or "none"
    return "action" if kind == "none" and inc.get("actions") else kind


def approval_wait(transitions: list[dict]) -> float | None:
    """Seconds spent waiting for a person, over every approval round. None if nobody was asked."""
    waits = [after["ts"] - t["ts"] for t, after in zip(transitions, transitions[1:])
             if t["to_state"] == "AWAITING_APPROVAL"]
    return sum(waits) if waits else None


def overview(incidents: list[dict], transitions) -> dict:
    """`incidents` started in the period; `transitions(id)` returns one incident's state changes.
    DROPPED ones (noise, or closed by a restart) are left out, so the outcomes always add up to `total`."""
    kept = [i for i in incidents if i["state"] != "DROPPED"]
    outcome = {i["id"]: OUTCOME.get(i["state"], "open") for i in kept}
    fixed = [i for i in kept if outcome[i["id"]] == "fixed"]
    waits = [w for i in fixed if i["approver"] != AUTO_APPROVER
             and (w := approval_wait(transitions(i["id"]))) is not None]
    count = Counter(outcome.values())
    return {
        "total": len(kept), "fixed": count["fixed"], "handed": count["handed"], "open": count["open"],
        "noise": len(incidents) - len(kept), "tokens": sum(i["tokens"] or 0 for i in incidents),
        "auto": sum(1 for i in fixed if i["approver"] == AUTO_APPROVER),
        # Extra agents (MULTI_AGENT). An objection that a second investigation settled counts too.
        "reviewed": sum(1 for i in incidents if i.get("review")),
        "objected": sum(1 for i in incidents if (r := i.get("review")) and (r["result"] == "disagreed" or r.get("again"))),
        "median_fix_s": median(i["resolved"] - i["created"] for i in fixed) if fixed else None,
        "median_wait_s": median(waits) if waits else None,
        "causes": [{"cause": c, "count": n} for c, n in Counter(cause(i) for i in kept).most_common()],
        "items": [{"created": i["created"], "outcome": outcome[i["id"]]} for i in kept],
    }


def attention(store, started: list[dict]) -> list[dict]:
    """What a person should look at now: every open incident (waiting for approval first), then problems
    handed to an engineer in the period, unless the same service has a newer incident."""
    now_open = sorted(store.open_incidents(), key=lambda i: (i["state"] != "AWAITING_APPROVAL", -i["created"]))
    latest = {(i["namespace"], i["workload"]): i for i in started if i["state"] != "DROPPED"}   # oldest first, so the newest wins
    handed = [i for i in latest.values() if i["state"] == "ESCALATED"]
    rows = now_open + sorted(handed, key=lambda i: -i["created"])
    return [{k: i[k] for k in ("id", "workload", "namespace", "state", "title", "created")} for i in rows[:MAX_ATTENTION]]


def page(store, hours: int) -> dict:
    """The period, the period of the same length before it (for comparison), and what needs a person."""
    now, span = time.time(), hours * 3600
    rows = store.started_since(now - 2 * span)
    current = [i for i in rows if i["created"] >= now - span]
    before = overview([i for i in rows if i["created"] < now - span], store.transitions)
    return {"hours": hours, **overview(current, store.transitions),
            "previous": {k: before[k] for k in ("total", "fixed", "handed", "auto", "median_fix_s", "median_wait_s", "tokens")},
            "attention": attention(store, current)}
