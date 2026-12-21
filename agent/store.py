"""SQLite incident store. Every state change is a row in `transitions`, which gives
the scoreboard its timings for free."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

STATES = [
    "DETECTED", "TRIAGED", "INVESTIGATING", "FIX_PROPOSED", "AWAITING_APPROVAL",
    "APPLYING", "VERIFYING", "RESOLVED", "ROLLED_BACK", "ESCALATED", "DROPPED",
]
TERMINAL = {"RESOLVED", "ESCALATED", "DROPPED"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL, namespace TEXT, workload TEXT,
  state TEXT NOT NULL, severity TEXT, title TEXT,
  created REAL, updated REAL, resolved REAL,
  triage TEXT, diagnosis TEXT, fix TEXT, gate TEXT,
  pr_url TEXT, pr_number INTEGER, merge_sha TEXT,
  approver TEXT, reject_reason TEXT, outcome TEXT,
  attempts INTEGER DEFAULT 0, tokens INTEGER DEFAULT 0, llm_ms INTEGER DEFAULT 0, llm_calls INTEGER DEFAULT 0,
  mode TEXT DEFAULT 'notrust', trust_reason TEXT, actions TEXT, cleared REAL,
  second_opinion TEXT, review TEXT
);
CREATE TABLE IF NOT EXISTS transitions (
  incident_id INTEGER, from_state TEXT, to_state TEXT, ts REAL, note TEXT);
CREATE TABLE IF NOT EXISTS signals (
  incident_id INTEGER, source TEXT, symptom TEXT, severity TEXT, summary TEXT, evidence TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS steps (
  incident_id INTEGER, ts REAL, kind TEXT, name TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS premerge (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, pr INTEGER, head_sha TEXT, tree TEXT, state TEXT, detail TEXT,
  workload TEXT, symptoms TEXT, incident_id INTEGER, title TEXT, url TEXT, author TEXT, seconds REAL);
CREATE INDEX IF NOT EXISTS idx_inc_key ON incidents(key, state);
CREATE INDEX IF NOT EXISTS idx_sig_inc ON signals(incident_id);
CREATE INDEX IF NOT EXISTS idx_tr_inc ON transitions(incident_id);
"""

JSON_COLS = {"triage", "diagnosis", "fix", "gate", "actions", "second_opinion", "review"}


class Result:
    """What a statement returned, read completely while the store's lock is held. Threads share one connection,
    and reading rows from a cursor while another thread runs a statement gives wrong rows or an error."""

    def __init__(self, cur: sqlite3.Cursor):
        self._rows = cur.fetchall()
        self.lastrowid, self.rowcount = cur.lastrowid, cur.rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list:
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # Databases created before these columns existed.
            for col in ("llm_calls INTEGER DEFAULT 0", "mode TEXT DEFAULT 'notrust'", "trust_reason TEXT",
                        "actions TEXT", "cleared REAL", "second_opinion TEXT", "review TEXT"):
                try:
                    self._db.execute(f"ALTER TABLE incidents ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass

    def _x(self, sql: str, args=()):
        with self._lock:
            return Result(self._db.execute(sql, args))

    # incidents
    def create(self, key: str, namespace: str, workload: str, severity: str, title: str,
               mode: str = "notrust") -> int:
        now = time.time()
        cur = self._x("INSERT INTO incidents(key,namespace,workload,state,severity,title,created,updated,mode)"
                      " VALUES(?,?,?,?,?,?,?,?,?)",
                      (key, namespace, workload, "DETECTED", severity, title, now, now, mode))
        iid = cur.lastrowid
        self._x("INSERT INTO transitions VALUES(?,?,?,?,?)", (iid, None, "DETECTED", now, title))
        return iid

    def open_for_key(self, key: str) -> dict | None:
        ph = ",".join("?" * len(TERMINAL))
        row = self._x(f"SELECT * FROM incidents WHERE key=? AND state NOT IN ({ph}) ORDER BY id DESC LIMIT 1",
                      (key, *TERMINAL)).fetchone()
        return self._row(row)

    def last_closed_for_key(self, key: str) -> dict | None:
        ph = ",".join("?" * len(TERMINAL))
        row = self._x(f"SELECT * FROM incidents WHERE key=? AND state IN ({ph}) ORDER BY id DESC LIMIT 1",
                      (key, *TERMINAL)).fetchone()
        return self._row(row)

    def get(self, iid: int) -> dict | None:
        return self._row(self._x("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone())

    def list(self, limit: int = 50, include_cleared: bool = True) -> list[dict]:
        where = "" if include_cleared else "WHERE cleared IS NULL "
        rows = self._x(f"SELECT * FROM incidents {where}ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def started_since(self, since: float) -> list[dict]:
        """Every incident that started since `since`, oldest first, including ones cleared from the board."""
        return [self._row(r) for r in self._x("SELECT * FROM incidents WHERE created>=? ORDER BY created", (since,))]

    # Clearing only hides finished incidents from the scoreboard; nothing is deleted.
    def clear_finished(self, iid: int | None = None) -> int:
        """Hide finished incidents (one, or all of them). Open incidents are never cleared."""
        ph = ",".join("?" * len(TERMINAL))
        sql = f"UPDATE incidents SET cleared=? WHERE cleared IS NULL AND state IN ({ph})"
        args: tuple = (time.time(), *TERMINAL)
        if iid is not None:
            sql, args = sql + " AND id=?", (*args, iid)
        return self._x(sql, args).rowcount

    def restore_cleared(self) -> int:
        return self._x("UPDATE incidents SET cleared=NULL WHERE cleared IS NOT NULL").rowcount

    def cleared_count(self) -> int:
        return self._x("SELECT COUNT(*) FROM incidents WHERE cleared IS NOT NULL").fetchone()[0]

    def open_incidents(self) -> list[dict]:
        ph = ",".join("?" * len(TERMINAL))
        return [self._row(r) for r in self._x(f"SELECT * FROM incidents WHERE state NOT IN ({ph})", tuple(TERMINAL))]

    def update(self, iid: int, **fields) -> None:
        if not fields:
            return
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if k in JSON_COLS and v is not None else v for k, v in fields.items()]
        self._x(f"UPDATE incidents SET {cols} WHERE id=?", (*vals, iid))

    def add_usage(self, iid: int, tokens: int, ms: int, calls: int = 0) -> None:
        self._x("UPDATE incidents SET tokens=tokens+?, llm_ms=llm_ms+?, llm_calls=llm_calls+? WHERE id=?",
                (tokens, ms, calls, iid))

    def transition(self, iid: int, to_state: str, note: str = "") -> str:
        assert to_state in STATES, to_state
        cur = self.get(iid)
        now = time.time()
        extra = {"resolved": now} if to_state in TERMINAL else {}
        self.update(iid, state=to_state, **extra)
        self._x("INSERT INTO transitions VALUES(?,?,?,?,?)", (iid, cur["state"], to_state, now, note))
        return cur["state"]

    def transitions(self, iid: int) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM transitions WHERE incident_id=? ORDER BY ts", (iid,))]

    # signals & steps
    def add_signal(self, iid: int, sig) -> None:
        self._x("INSERT INTO signals VALUES(?,?,?,?,?,?,?)",
                (iid, sig.source, sig.symptom, sig.severity, sig.summary, json.dumps(sig.evidence), sig.ts))

    def signals(self, iid: int, since: float = 0) -> list[dict]:
        rows = self._x("SELECT * FROM signals WHERE incident_id=? AND ts>=? ORDER BY ts", (iid, since)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["evidence"] = json.loads(d["evidence"] or "[]")
            out.append(d)
        return out

    def add_step(self, iid: int, kind: str, name: str, detail: str = "") -> None:
        self._x("INSERT INTO steps VALUES(?,?,?,?,?)", (iid, time.time(), kind, name, detail[:4000]))

    def steps(self, iid: int) -> list[dict]:
        return [dict(r) for r in self._x("SELECT * FROM steps WHERE incident_id=? ORDER BY ts", (iid,))]

    def prs_since(self, since: float) -> int:
        return self._x("SELECT COUNT(*) FROM incidents WHERE pr_number IS NOT NULL AND updated>=?",
                       (since,)).fetchone()[0]

    def auto_applied_since(self, since: float, approver: str) -> int:
        return self._x("SELECT COUNT(DISTINCT i.id) FROM incidents i JOIN transitions t ON t.incident_id=i.id"
                       " WHERE i.approver=? AND t.to_state='APPLYING' AND t.ts>=?", (approver, since)).fetchone()[0]

    def actions_since(self, since: float) -> int:
        """Incidents with cluster actions that started applying since `since`."""
        return self._x("SELECT COUNT(DISTINCT i.id) FROM incidents i JOIN transitions t ON t.incident_id=i.id"
                       " WHERE i.actions IS NOT NULL AND t.to_state='APPLYING' AND t.ts>=?", (since,)).fetchone()[0]

    # pre-merge checks of developers' pull requests (agent/premerge.py)
    def premerge_add(self, pr: int, head_sha: str, tree: str, state: str, detail: str, workload: str,
                     symptoms: list[str], incident_id: int | None, title: str, url: str, author: str, seconds: float) -> None:
        self._x("INSERT INTO premerge(ts,pr,head_sha,tree,state,detail,workload,symptoms,incident_id,title,url,author,seconds)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), pr, head_sha, tree, state, detail, workload, json.dumps(symptoms), incident_id, title, url,
                 author, seconds))

    def premerge_last(self, pr: int) -> dict | None:
        row = self._x("SELECT * FROM premerge WHERE pr=? ORDER BY id DESC LIMIT 1", (pr,)).fetchone()
        return dict(row) if row else None

    def premerge_list(self, limit: int = 20) -> list[dict]:
        """The latest result of each pull request, newest first."""
        rows = self._x("SELECT * FROM premerge WHERE id IN (SELECT MAX(id) FROM premerge GROUP BY pr)"
                       " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(r), "symptoms": json.loads(r["symptoms"] or "[]")} for r in rows]

    @staticmethod
    def _row(row) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        for k in JSON_COLS:
            if d.get(k):
                d[k] = json.loads(d[k])
        return d
