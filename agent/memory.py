"""Devon's memory: what happened in past incidents, and rules the team taught it. SQLite only.

Lessons: one per finished incident (resolved, escalated or rolled back), built from Devon's own
structured records, never from free text in the cluster: the fingerprint (workload, symptoms, files),
the cause, what fixed it, and what was refused (a human rejection with its reason, a gate or sandbox
failure, a revert). recall() finds the lessons that match a new incident by plain overlap scoring,
no embeddings, so it's predictable and easy to explain why #5 was recalled.

The cause is the model's own words, so each lesson says how far to believe it (cause_status):
"confirmed" (a fix based on it was applied and the service stayed healthy), "disproved" (a fix based
on it was applied and did not help) or "unconfirmed" (it was never tested).

Rules: standing instructions from approvers: every rejection reason becomes one, and approvers can
add (/remember) or drop (/forget) them in Telegram. Both are added after the evidence pack, as evidence
from this team's history; the prompt says current evidence wins when they disagree.

Memory is a hint, never a permission: no gate or Trust check reads it, and the blind second opinion
(agent/second_opinion.py) never gets it, because past lessons are Devon's own earlier answers.
"""

from __future__ import annotations

import json
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons (
  id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id INTEGER UNIQUE, ts REAL,
  namespace TEXT, workload TEXT, symptoms TEXT, files TEXT, fix_class TEXT,
  outcome TEXT, root_cause TEXT, worked TEXT, failed TEXT, duration REAL, cause_status TEXT);
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, namespace TEXT, text TEXT, who TEXT,
  source TEXT, incident_id INTEGER, active INTEGER DEFAULT 1);
"""
MAX_RULES = 20          # newest first; older rules drop out of the prompt (still listed by /rules)
MAX_RULE_CHARS = 300
# What differs between repeats of the same incident: PR numbers, times, pod names, a CronJob's run number.
_VARIES = re.compile(r"PR #\d+|\b(?:\d+m)?\d+s\b|\b[Pp]od[/ ]\S+|-\d{6,}\b")
CAUSE_WORDS = {"confirmed": "Cause (confirmed)", "unconfirmed": "Suspected cause (unconfirmed)",
               "disproved": "Suspected cause (disproved: its fix did not help)"}
MIN_SCORE = 4           # e.g. same workload + one shared symptom, or two shared symptoms/files


def _short(text: str, n: int) -> str:
    """One line that SQLite can store, whatever the model or a person wrote."""
    text = re.sub(r"\s+", " ", str(text or "")).strip().encode("utf-8", "replace").decode()
    return text if len(text) <= n else text[: n - 1] + "…"


def _dur(s: float | None) -> str:
    if not s:
        return "?"
    s = int(s)
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


class Memory:
    def __init__(self, store):
        self.store = store
        with store._lock:
            store._db.executescript(SCHEMA)
            if "cause_status" not in {r[1] for r in store._db.execute("PRAGMA table_info(lessons)")}:
                store._db.execute("ALTER TABLE lessons ADD COLUMN cause_status TEXT")  # databases from before labels
                store._db.execute("UPDATE lessons SET cause_status = CASE outcome WHEN 'resolved' THEN 'confirmed' "
                                  "WHEN 'rolled_back' THEN 'disproved' ELSE 'unconfirmed' END")

    # ------------------------------------------------------------------ writing
    def record(self, iid: int) -> dict | None:
        """Turn a finished incident into a lesson. Dropped incidents and Devon's own failures
        (model down, agent error) teach nothing about the cluster and are skipped."""
        inc = self.store.get(iid)
        if not inc or inc["state"] not in ("RESOLVED", "ESCALATED") or inc.get("outcome") == "error":
            return None
        d, fix = inc.get("diagnosis") or {}, inc.get("fix") or {}
        tr = self.store.transitions(iid)
        rolled_back = any(t["to_state"] == "ROLLED_BACK" for t in tr)
        outcome = "resolved" if inc["state"] == "RESOLVED" else ("rolled_back" if rolled_back else "escalated")
        # A cluster action that didn't help has nothing to revert, so it escalates straight from VERIFYING.
        if outcome == "resolved":
            cause = "unconfirmed" if (d.get("commit_check") or {}).get("status") == "failed" else "confirmed"
        else:
            cause = "disproved" if any(t["to_state"] == "VERIFYING" for t in tr) or rolled_back else "unconfirmed"

        failed: list[str] = []
        for t in tr:
            note = t["note"] or ""
            if t["to_state"] == "INVESTIGATING" and note.startswith("rejected by"):
                failed.append(f"human {_short(note, 200)}")                        # "human rejected by rani: reason"
            elif t["to_state"] == "ROLLED_BACK":
                failed.append(f"fix applied, but it did not help: {_short(note, 160)}")  # the revert itself may have failed
        seen_checks = set()
        for st in self.store.steps(iid):
            if st["kind"] != "gate":
                continue
            try:
                checks = json.loads(st["detail"] or "[]")
            except (TypeError, ValueError):
                continue
            for c in checks if isinstance(checks, list) else []:
                if isinstance(c, dict) and not c.get("ok") and c.get("name") not in seen_checks:
                    seen_checks.add(c.get("name"))
                    failed.append(f"a fix failed the {c.get('name')} check: {_short(c.get('detail'), 160)}")
        if outcome == "escalated":
            failed.append(f"escalated: {_short(tr[-1]['note'] if tr else '', 200)}")

        worked = ""
        if outcome == "resolved":
            how = _short(fix.get("title") or "fix", 160)
            via = f" (PR #{inc['pr_number']})" if inc.get("pr_number") else (" (cluster action)" if inc.get("actions") else "")
            worked = f"{how}{via}, verified in {_dur((inc['resolved'] or 0) - inc['created'])}"
        lesson = {
            "incident_id": iid, "ts": time.time(), "namespace": inc["namespace"], "workload": inc["workload"],
            "symptoms": sorted({s["symptom"] for s in self.store.signals(iid)}),
            "files": sorted((fix.get("new_files") or {}).keys()),
            "fix_class": _short(d.get("fix_class"), 40), "outcome": outcome,
            "root_cause": _short(d.get("root_cause"), 300), "worked": worked, "failed": failed[:5],
            "cause_status": cause, "duration": ((inc["resolved"] or time.time()) - inc["created"]),
        }
        self.store._x("INSERT OR REPLACE INTO lessons(incident_id, ts, namespace, workload, symptoms, files, fix_class,"
                      " outcome, root_cause, worked, failed, duration, cause_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (iid, lesson["ts"], lesson["namespace"], lesson["workload"], json.dumps(lesson["symptoms"]),
                       json.dumps(lesson["files"]), lesson["fix_class"], outcome, lesson["root_cause"], worked,
                       json.dumps(lesson["failed"]), lesson["duration"], cause))
        return lesson

    def backfill(self, limit: int = 500) -> int:
        """Lessons for finished incidents that have none (incidents from before memory existed)."""
        rows = self.store._x("SELECT id FROM incidents WHERE state IN ('RESOLVED','ESCALATED') AND id NOT IN "
                             "(SELECT incident_id FROM lessons) ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return sum(1 for (iid,) in rows if self.record(iid))

    def add_rule(self, text: str, who: str, namespace: str = "", source: str = "remember",
                 incident_id: int | None = None) -> int:
        text = _short(text, MAX_RULE_CHARS)
        cur = self.store._x("INSERT INTO rules(ts, namespace, text, who, source, incident_id) VALUES(?,?,?,?,?,?)",
                            (time.time(), namespace, text, who, source, incident_id))
        return cur.lastrowid

    def forget_rule(self, rule_id: int) -> bool:
        return self.store._x("UPDATE rules SET active = 0 WHERE id = ? AND active = 1", (rule_id,)).rowcount > 0

    # ------------------------------------------------------------------ reading
    def lessons(self) -> list[dict]:
        rows = self.store._x("SELECT * FROM lessons ORDER BY ts DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("symptoms", "files", "failed"):
                d[k] = json.loads(d[k] or "[]")
            out.append(d)
        return out

    def rules(self, namespace: str | None = None, active_only: bool = True) -> list[dict]:
        """Rules for one namespace (plus the ones that apply everywhere), or all of them with None."""
        where, args = ["1"], []
        if namespace is not None:
            where.append("(namespace = '' OR namespace = ?)")
            args.append(namespace)
        if active_only:
            where.append("active = 1")
        sql = f"SELECT * FROM rules WHERE {' AND '.join(where)} ORDER BY ts DESC"
        return [dict(r) for r in self.store._x(sql, tuple(args)).fetchall()]

    def failed_fixes(self, incident_ids: list[int]) -> list[int]:
        """Which of these past incidents had a fix that was applied and did not help."""
        ids = set(incident_ids)
        return sorted(les["incident_id"] for les in self.lessons() if les["incident_id"] in ids and les["cause_status"] == "disproved")

    def recall(self, namespace: str, workload: str, symptoms: set[str], files: set[str] = frozenset(),
               exclude: int | None = None, k: int = 3) -> list[tuple[int, dict]]:
        """Past lessons like this incident, best first: same workload +3, each shared symptom +2, each
        shared file +2 (not network policies: every incident lists those). Ties: lessons with something
        refused first (the costliest to forget), then newest.
        Repeats with the same result are one lesson (the newest) with a count in "times", so they
        can't push a different lesson out."""
        scored = []
        for les in self.lessons():
            if les["incident_id"] == exclude or les["namespace"] != namespace:
                continue
            score = (3 if les["workload"] == workload else 0) + 2 * len(set(les["symptoms"]) & set(symptoms)) \
                + 2 * sum("/network/" not in f for f in set(les["files"]) & set(files))
            if score >= MIN_SCORE:
                scored.append((score, bool(les["failed"]), les["ts"], les))
        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        found: dict[tuple, tuple[int, dict]] = {}
        for score, _, _, les in scored:
            key = (les["workload"], tuple(les["symptoms"]), tuple(les["files"]), les["fix_class"], les["outcome"], les["cause_status"],
                   _VARIES.sub("", les["worked"]),
                   tuple(_VARIES.sub("", f) for f in les["failed"]))
            if key in found:
                found[key][1]["times"] += 1
            else:
                found[key] = (score, {**les, "times": 1})
        return list(found.values())[:k]

    def evidence(self, namespace: str, workload: str, symptoms: set[str], files: set[str] = frozenset(),
                 exclude: int | None = None) -> tuple[str, list[int]]:
        """The evidence-pack sections, and the ids of the incidents recalled."""
        hits = self.recall(namespace, workload, symptoms, files, exclude)
        parts, ids = [], []
        if hits:
            lines = []
            for _, les in hits:
                ids.append(les["incident_id"])
                line = (f"- #{les['incident_id']} {les['workload']} ({', '.join(les['symptoms'][:4]) or 'n/a'}"
                        f"{', same result %d times' % les['times'] if les['times'] > 1 else ''}) -> "
                        f"{les['outcome']}. {CAUSE_WORDS[les['cause_status']]}: {les['root_cause'] or 'n/a'}")
                if les["worked"]:
                    line += f" What fixed it: {les['worked']}."
                for f in les["failed"][:3]:
                    line += f" Did NOT work: {f}."
                lines.append(line)
            parts.append("## Seen before (Devon's memory of similar past incidents)\n" + "\n".join(lines))
        rules = self.rules(namespace)[:MAX_RULES]
        if rules:
            parts.append("## Team rules (from approvers; follow them)\n" +
                         "\n".join(f"- [{r['id']}] {r['text']} ({r['who']})" for r in rules))
        return "\n\n".join(parts), ids


def explain(store, inc: dict) -> dict | None:
    """What Devon's memory put in front of the model for this incident: the lessons recalled, and the team
    rules as they read then (from the recorded step, because rules can be dropped later). None if nothing was."""
    step = next((s for s in reversed(store.steps(inc["id"])) if s["kind"] == "memory" and s["name"].startswith("recalled")), None)
    if not step:
        return None
    recalled = (inc.get("diagnosis") or {}).get("recalled") or []
    by_id = {les["incident_id"]: les for les in Memory(store).lessons()} if recalled else {}
    times = {int(n): int(t) for n, t in re.findall(r"^- #(\d+) .*?, same result (\d+) times\)", step["detail"], re.M)}
    lessons = [{**{k: by_id[n][k] for k in ("incident_id", "workload", "namespace", "outcome", "root_cause", "worked", "failed", "ts", "cause_status")},
                "times": times.get(n, 1)}
               for n in recalled if n in by_id]
    rules = re.findall(r"^- \[\d+\] (.+)$", step["detail"].partition("## Team rules")[2], re.M)
    return {"lessons": lessons, "rules": rules}
