"""Memory: what happened the last times something like this broke.

Built from the incident store, so it also remembers fixes that were rejected or rolled back; the
postmortems in git only cover incidents that ended well. No model call.

It is a hint for Devon's own investigations only. No check reads it, so a past success can't earn a fix
less scrutiny, and the blind second opinion never gets it: these are Devon's own earlier answers."""

from __future__ import annotations

import re
import time

MAX_LESSONS = 3
LESSON_CHARS = 700
OBJECT = re.compile(r"\b(Pod|Job)/\S+")  # names differ every time; the lesson is the same


def _line(text, n: int) -> str:
    """One short, storable line, whatever the model once returned."""
    text = " ".join(str(text or "").split()).encode("utf-8", "replace").decode()
    return text if len(text) <= n else text[:n - 1] + "…"


def outcomes(inc: dict, transitions: list[dict]) -> list[str]:
    """Each fix that was tried for an incident and how it ended, latest first."""
    out, title, applied = [], None, False
    for t in transitions:
        state, note = t["to_state"], t["note"] or ""
        fix = f"\"{_line(title, 80)}\""
        if state == "FIX_PROPOSED":
            title, applied = note, False
        elif state == "APPLYING":
            applied = True
        elif state == "INVESTIGATING":
            if title and note.startswith("rejected by "):
                out.append(f"{fix} was REJECTED by a human: {_line(note.partition(': ')[2], 120)}")
            title = None
        elif state == "ROLLED_BACK":
            out.append(f"{fix} was applied and did NOT help")
            title = None
        elif state == "RESOLVED" and title:
            out.append(f"{fix} WORKED")
        elif state == "ESCALATED" and inc.get("outcome") != "error":  # an error says nothing about the fix
            if title and applied:
                out.append(f"{fix} was applied and did NOT help" if "did not resolve the problem" in note
                           else f"{fix} could not be completed" if "cluster action failed" in note
                           else f"{fix} was applied, but not confirmed to work")
            elif title:
                out.append(f"{fix} was not applied")
            elif not out:
                reason = (inc.get("diagnosis") or {}).get("escalate_reason") or note
                out.append(f"no fix by Devon, handed to a human: {_line(reason, 120)}")
    return out[::-1]


def similar(store, inc: dict) -> list[dict]:
    """Finished incidents in the same namespace that share a symptom: the same workload first, then the
    largest overlap. Repeats with the same result are one entry with a count."""
    now = {s["symptom"] for s in store.signals(inc["id"])}
    found: dict[tuple, dict] = {}
    for old in store.finished(inc["namespace"], inc["id"]):  # newest first
        shared = now & old["symptoms"]
        if not shared:
            continue
        lines = outcomes(old, store.transitions(old["id"]))
        if not lines:
            continue
        key = (old["workload"], str((old.get("diagnosis") or {}).get("fix_class")),
               tuple(OBJECT.sub(r"\1", x) for x in lines))
        if key in found:
            found[key]["times"] += 1
            continue
        rank = (old["workload"] == inc["workload"], len(shared) / len(now | old["symptoms"]))
        found[key] = {"inc": old, "outcomes": lines, "rank": rank, "times": 1}
    return sorted(found.values(), key=lambda f: f["rank"], reverse=True)[:MAX_LESSONS]


def describe(found: list[dict]) -> str:
    out = []
    for f in found:
        inc, d = f["inc"], f["inc"].get("diagnosis") or {}
        hours = (time.time() - inc["created"]) / 3600
        ago = f"{hours / 24:.0f}d ago" if hours >= 48 else f"{hours:.0f}h ago"
        times = f", happened {f['times']} times" if f["times"] > 1 else ""
        head = f"- #{inc['id']} {inc['workload']} ({ago}{times}), {_line(', '.join(sorted(inc['symptoms'])), 80)}. "
        # Outcomes before the diagnosis: they are the lesson, and must survive the cap.
        out.append(_line(f"{head}Fixes, latest first: {'; '.join(f['outcomes'][:2])}. "
                         f"Diagnosis then: {_line(d.get('root_cause') or 'unknown', 160)}", LESSON_CHARS))
    return "\n".join(out)
