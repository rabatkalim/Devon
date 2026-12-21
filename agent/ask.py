"""Questions about past operations, answered from the incident history.

The model gets a digest and no tools, so a question can't change anything. It may pick which chart fits, but
the counts in the chart come from the store, and incidents it cites are dropped unless they were in the digest."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter

from agent.llm import prompts
from agent.llm.client import LLMError
from agent.overview import cause, overview
from agent.store import TERMINAL
from agent.trust import AUTO_APPROVER

PERIODS = (1, 24, 7 * 24, 30 * 24)      # hours; the same choices as the overview page
GROUPS = ("time", "cause", "service")
MAX_DIGEST_CHARS = 14000
MAX_CITED = 5
TIMEOUT_S = 45                          # the client retries for minutes; a person at a web page won't wait that long


STATE = {"RESOLVED": "fixed", "ESCALATED": "handed to an engineer", "AWAITING_APPROVAL": "waiting for a person to approve the fix"}
CAUSE = {"resources": "memory or CPU settings", "image": "wrong image version", "config": "app configuration", "probe": "health check settings",
         "selector": "service routing", "replicas": "number of copies", "networkpolicy": "network rules", "pvc_size": "storage size",
         "action": "stuck pod or job", "none": "outside Devon's control, such as an application bug", "undiagnosed": "not known yet"}
PERIOD = {1: "last hour", 24: "last 24 hours", 168: "last 7 days", 720: "last 30 days (this month)"}
# "What is waiting for my approval?" is a question, whatever a small model makes of the word approval.
QUESTION = re.compile(r"\s*(what|which|who|whose|why|how|when|where|מה|מי|למה|מדוע|איך|כמה|מתי|איפה|איזה|אילו)\b", re.I)
ORDER = re.compile(r"\s*(please\s+|(can|could|will|would) you\s+(please\s+)?)?(approve|reject|restart|delete|merge|apply|deploy|scale|roll\s?back|תאשר|אשר|תדחה|דחה)", re.I)
NO_CHANGES = "Nothing was changed. This page only answers questions; approve or reject a fix on the Incidents page."


def _when(ts: float) -> str:
    return time.strftime("%a %Y-%m-%d %H:%M", time.localtime(ts))


def _took(seconds: float | None) -> str | None:
    """Durations are written out here: small models get the arithmetic wrong."""
    if seconds is None:
        return None
    m, s = divmod(round(seconds), 60)
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m {s:02d}s" if m else f"{s}s"


def _approved_by(who: str | None) -> str | None:
    return {AUTO_APPROVER: "nobody, Devon applied it automatically", "web": "someone on the web page"}.get(who, who)


def _line(i: dict) -> dict:
    d, fix = i.get("diagnosis") or {}, i.get("fix") or {}
    row = {
        "id": i["id"], "service": f"{i['namespace']}/{i['workload']}", "started": _when(i["created"]),
        "status": STATE.get(i["state"], "Devon is working on it"),
        "took": _took(i["resolved"] - i["created"]) if i.get("resolved") else None,
        "problem": i["title"], "cause": d.get("root_cause"), "cause_type": CAUSE.get(cause(i)),
        "commit": d.get("suspect_commit"), "commit_author": (d.get("suspect_author") or {}).get("name"),
        "change": d.get("suspect_change"), "fix": fix.get("title"), "approved_by": _approved_by(i.get("approver")),
        "why_escalated": d.get("escalate_reason"), "pr": i.get("pr_url"),
        "cluster_actions": [f"delete {s.get('kind')}/{s.get('name')}" for s in (i.get("actions") or {}).get("steps") or []],
    }
    return {k: v[:300] if isinstance(v, str) else v for k, v in row.items() if v not in (None, "", [])}


def _totals(rows: list[dict], transitions) -> dict:
    o = overview(rows, transitions)
    return {"problems": o["total"], "fixed": o["fixed"], "fixed_automatically": o["auto"], "fixed_after_approval": o["fixed"] - o["auto"],
            "handed_to_an_engineer": o["handed"], "still_open": o["open"], "typical_time_to_fix": _took(o["median_fix_s"]) or "no fixes",
            "typical_wait_for_approval": _took(o["median_wait_s"]) or "nobody was asked",
            "by_cause": {CAUSE.get(c["cause"], c["cause"]): c["count"] for c in o["causes"]},
            "by_service": {r["name"]: r["count"] for r in services(rows)}}


def services(incidents: list[dict]) -> list[dict]:
    count = Counter(f"{i['namespace']}/{i['workload']}" for i in incidents if i["state"] != "DROPPED")
    return [{"name": n, "count": c} for n, c in count.most_common()]


def digest(incidents: list[dict], transitions, now: float) -> tuple[str, set[int]]:
    """Totals per period plus one line per incident, newest first, cut to a size a small model can read."""
    totals = {PERIOD[h]: _totals([i for i in incidents if i["created"] >= now - h * 3600], transitions) for h in PERIODS}
    kept = [i for i in reversed(incidents) if i["state"] != "DROPPED"]
    lines, ids, size = [], set(), 0
    for i in kept:
        line = json.dumps(_line(i), ensure_ascii=False)
        if size + len(line) > MAX_DIGEST_CHARS:
            lines.append(f"({len(kept) - len(ids)} older incidents are only in the totals)")
            break
        lines.append(line)
        ids.add(i["id"])
        size += len(line)
    is_open = [f"#{i['id']} {i['namespace']}/{i['workload']}: " + (f"waiting for a person to approve this fix: {(i.get('fix') or {}).get('title')}"
               if i["state"] == "AWAITING_APPROVAL" else "Devon is working on it, there is nothing to approve") for i in kept if i["state"] not in TERMINAL]
    return (f"Now: {_when(now)}\n\n## Totals\n{json.dumps(totals)}\n\n## Open right now\n" + ("\n".join(is_open) or "nothing") +
            "\n\n## Incidents, newest first\n" + "\n".join(lines)), ids


def chart(want, incidents: list[dict], transitions, now: float) -> dict | None:
    if not isinstance(want, dict) or want.get("group") not in GROUPS or want.get("hours") not in PERIODS:
        return None
    group, hours = want["group"], want["hours"]
    rows = [i for i in incidents if i["created"] >= now - hours * 3600 and i["state"] != "DROPPED"]
    if not rows:
        return None
    out = {"group": group, "hours": hours, "total": len(rows)}
    if group == "time":
        return {**out, "items": overview(rows, transitions)["items"]}
    if group == "cause":
        return {**out, "rows": [{"name": c["cause"], "count": c["count"]} for c in overview(rows, transitions)["causes"]]}
    return {**out, "rows": services(rows)}


async def ask(llm, store, question: str) -> dict:
    now = time.time()
    incidents = store.started_since(now - PERIODS[-1] * 3600)
    text, ids = digest(incidents, store.transitions, now)
    # The fast model: a question must not use up the rate limit that fixing incidents depends on.
    try:
        r = await asyncio.wait_for(llm.json(prompts.ASK, f"<history>\n{text}\n</history>\n\nQuestion: {question}"), TIMEOUT_S)
    except TimeoutError as e:
        raise LLMError("no answer in time") from e
    by_id = {i["id"]: i for i in incidents}
    cited = [n for n in dict.fromkeys(x for x in r.get("incidents") or [] if type(x) is int) if n in ids][:MAX_CITED]
    answer = r.get("answer")
    if ORDER.match(question) or r.get("asks_for_change") is True and not QUESTION.match(question):
        answer = NO_CHANGES         # code's words, not the model's: it must never sound as if it had acted
    return {
        "answer": answer.strip()[:1500] if isinstance(answer, str) and answer.strip() else "Devon could not answer that from the incident history.",
        "incidents": [{k: by_id[n][k] for k in ("id", "workload", "namespace", "state", "title", "created")} for n in cited],
        "chart": chart(r.get("chart"), incidents, store.transitions, now),
    }
