"""Eval harness (A2-4): run catalog faults through the real loop and measure Devon.

    uv run python -m tests.eval.harness --runs 3                       # every fault, 3 times
    uv run python -m tests.eval.harness --faults oom-limit bad-image --approve
    make eval RUNS=3

Each run: reset to baseline -> wait until the agent is quiet -> inject the fault (a commit to the gitops
repo, like `devon-chaos inject`) -> follow the agent's incident through its API until it finishes ->
score it. With --approve, fixes waiting for approval are approved through the API (as "eval"), so the
run measures time to resolve; without it, the run stops at the proposal.

Per run: correct diagnosis (fix class and suspect commit), correct outcome (resolved, or escalated for
faults that need a human), time to fix, tokens and model calls. Output: a CSV with every run and a
markdown table per fault for the closing slide (in .work/eval/ by default).

This pushes commits to the gitops repo and changes the cluster through ArgoCD: run it on the demo setup,
not on anything shared. The scoring functions below are pure and unit-tested (tests/test_eval.py).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import statistics
import sys
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import httpx

from agent.config import ROOT
from chaos import cli as chaos

TERMINAL = {"RESOLVED", "ESCALATED", "DROPPED"}
DECIDED = TERMINAL | {"AWAITING_APPROVAL"}


@dataclass
class Run:
    fault: str
    run: int
    incident: int | None
    state: str                  # final state, or "TIMEOUT" / "NO_INCIDENT"
    expected_class: str
    got_class: str | None
    class_ok: bool
    commit_ok: bool             # the model named the injected commit as the cause
    diagnosis_ok: bool          # class_ok and commit_ok
    outcome_ok: bool            # resolved, or escalated when the fault needs a human
    time_to_detect_s: float | None
    time_to_fix_s: float | None
    tokens: int
    llm_calls: int
    approved_by: str | None
    note: str = ""


# --- scoring (pure) --------------------------------------------------------------------

def is_runtime(fault: chaos.Fault) -> bool:
    """Injected into a live pod, not committed (no suspect commit exists)."""
    return bool(getattr(fault, "runtime", False))


def pick_incident(incidents: list[dict], workload: str, namespace: str, after_id: int) -> dict | None:
    """The run's incident: the first new one for the faulted workload. Downstream symptoms on other
    workloads (frontend 502s when the api is down) are not the run's incident."""
    mine = [i for i in incidents if i["id"] > after_id and i["workload"] == workload
            and (i.get("namespace") in (None, "", namespace)) and i["state"] != "DROPPED"]
    return min(mine, key=lambda i: i["id"]) if mine else None


def score(fault_name: str, run: int, fault: chaos.Fault, inc: dict | None, injected_sha: str, injected_at: float,
          state_override: str | None = None) -> Run:
    expected = fault.fix_class
    if inc is None:
        return Run(fault_name, run, None, state_override or "NO_INCIDENT", expected, None, False, False, False, False,
                   None, None, 0, 0, None, "the agent never opened an incident for the workload")
    got = inc.get("fix_class")
    state = state_override or inc["state"]
    suspect = (inc.get("suspect_commit") or "").strip().lower()
    if is_runtime(fault):
        # A runtime fault (e.g. wedge) changes no file: the right diagnosis blames no commit, reports
        # fix_class "none" (that is how the model marks an action-only fix) and proposes a cluster action.
        steps = (inc.get("actions") or {}).get("steps") or []
        class_ok = got in (None, "none") and bool(steps)
        commit_ok = suspect in ("", "null", "none", "n/a")
    else:
        class_ok = got == expected
        commit_ok = bool(suspect) and len(suspect) >= 7 and injected_sha.lower().startswith(suspect[:12])
    if expected == "none":
        outcome_ok = state == "ESCALATED"
    else:
        outcome_ok = state == "RESOLVED"
    ttf = (inc["resolved"] - injected_at) if state == "RESOLVED" and inc.get("resolved") else None
    return Run(fault_name, run, inc["id"], state, expected, got, class_ok, commit_ok, class_ok and commit_ok, outcome_ok,
               round(inc["created"] - injected_at, 1), round(ttf, 1) if ttf is not None else None,
               int(inc.get("tokens") or 0), int(inc.get("llm_calls") or 0), inc.get("approver"),
               (inc.get("transitions") or [{}])[-1].get("note", "")[:200])


def summarize(runs: list[Run]) -> list[dict]:
    """One row per fault, in catalog order."""
    out = []
    for name in dict.fromkeys(r.fault for r in runs):
        rs = [r for r in runs if r.fault == name]
        ttf = [r.time_to_fix_s for r in rs if r.time_to_fix_s is not None]
        ttd = [r.time_to_detect_s for r in rs if r.time_to_detect_s is not None]
        out.append({
            "fault": name, "runs": len(rs), "expected": rs[0].expected_class,
            "diagnosis": sum(r.diagnosis_ok for r in rs) / len(rs),
            "fix_class": sum(r.class_ok for r in rs) / len(rs),
            "outcome": sum(r.outcome_ok for r in rs) / len(rs),
            "detect_s": statistics.mean(ttd) if ttd else None,
            "fix_s": statistics.mean(ttf) if ttf else None,
            "tokens": statistics.mean(r.tokens for r in rs),
        })
    return out


def markdown(rows: list[dict], approve: bool) -> str:
    pct = lambda x: f"{x:.0%}"  # noqa: E731
    sec = lambda x: "–" if x is None else f"{x:.0f}s"  # noqa: E731
    lines = ["| Fault | Runs | Correct diagnosis | Correct fix class | Correct outcome | Time to detect | Time to fix | Tokens |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        lines.append(f"| {r['fault']} ({r['expected']}) | {r['runs']} | {pct(r['diagnosis'])} | {pct(r['fix_class'])} | "
                     f"{pct(r['outcome'])} | {sec(r['detect_s'])} | {sec(r['fix_s'])} | {r['tokens']:.0f} |")
    if rows:
        n = sum(r["runs"] for r in rows)
        w = lambda k: sum(r[k] * r["runs"] for r in rows) / n  # noqa: E731
        fixes = [r["fix_s"] for r in rows if r["fix_s"] is not None]
        lines.append(f"| **All** | {n} | **{pct(w('diagnosis'))}** | {pct(w('fix_class'))} | **{pct(w('outcome'))}** | "
                     f"– | {sec(statistics.mean(fixes)) if fixes else '–'} | {w('tokens'):.0f} |")
    lines += ["", "Correct diagnosis = right fix class and the injected commit named as the cause. Correct outcome = "
              "resolved, or escalated to a human for faults that need one. For runtime faults (wedge) a correct "
              "diagnosis names no commit and proposes a cluster action. Times are from the injection."
              + ("" if approve else " Run without --approve: fixes stop at the proposal, so there is no time to fix.")]
    return "\n".join(lines)


# --- running (talks to the agent and pushes to the gitops repo) ----------------------------

class Agent:
    def __init__(self, url: str):
        self.url, self.c = url.rstrip("/"), httpx.Client(timeout=10)

    def incidents(self) -> list[dict]:
        return self.c.get(f"{self.url}/api/incidents", params={"limit": 100}).json()["incidents"]

    def approve(self, iid: int) -> str:
        return self.c.post(f"{self.url}/api/incidents/{iid}/approve", json={"who": "eval"}).json().get("message", "")

    def quiet(self) -> bool:
        return not any(i["state"] not in TERMINAL for i in self.incidents())


def wait(pred, timeout: float, poll: float = 5.0):
    end = time.time() + timeout
    while time.time() < end:
        if (hit := pred()):
            return hit
        time.sleep(poll)
    return None


def injected_head() -> str:
    r = chaos.repo()
    asyncio.run(r.sync())
    return asyncio.run(r.git("rev-parse", "HEAD")).strip()


def run_one(agent: Agent, name: str, n: int, approve: bool, timeout: float, settle: float) -> Run:
    fault = chaos.FAULTS[name]
    asyncio.run(chaos.reset())
    time.sleep(settle)  # ArgoCD syncs the baseline; leftovers from the last run finish
    if not wait(agent.quiet, timeout):
        print(f"  {name}#{n}: agent still busy after {timeout}s; scoring anyway", file=sys.stderr)
    after = max([i["id"] for i in agent.incidents()] or [0])
    injected_at = time.time()
    asyncio.run(chaos.apply([name], force=False))
    sha = "" if is_runtime(fault) else injected_head()
    namespace = fault.app  # each ArgoCD app syncs the namespace of the same name (demo, shop)

    def current():
        return pick_incident(agent.incidents(), fault.workload, namespace, after)

    inc, approved, end = None, False, time.time() + timeout
    while time.time() < end:
        inc = current()
        if inc and inc["state"] == "AWAITING_APPROVAL" and approve and not approved:
            print(f"  {name}#{n}: approving #{inc['id']}: {agent.approve(inc['id'])}")
            approved = True
        elif inc and (inc["state"] in TERMINAL or (inc["state"] == "AWAITING_APPROVAL" and not approve)):
            return score(name, n, fault, inc, sha, injected_at)
        time.sleep(5)
    return score(name, n, fault, inc, sha, injected_at, state_override="TIMEOUT")


def main(argv: list[str] | None = None) -> None:
    runnable = [n for n, f in chaos.FAULTS.items() if not f.needs and f.app == "demo"]
    p = argparse.ArgumentParser(prog="devon-eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--faults", nargs="+", choices=sorted(chaos.FAULTS), default=runnable)
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--agent", default="http://localhost:8088")
    p.add_argument("--approve", action="store_true", help="approve proposed fixes through the API, to measure time to fix")
    p.add_argument("--timeout", type=float, default=900, help="seconds per run")
    p.add_argument("--settle", type=float, default=60, help="seconds after each reset")
    p.add_argument("--out", type=Path, default=ROOT / ".work/eval")
    a = p.parse_args(argv)

    agent = Agent(a.agent)
    agent.incidents()  # fail early if the agent isn't up
    a.out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    runs: list[Run] = []
    for n in range(1, a.runs + 1):
        for name in a.faults:
            print(f"{name} run {n}/{a.runs}")
            r = run_one(agent, name, n, a.approve, a.timeout, a.settle)
            print(f"  -> #{r.incident} {r.state} class={r.got_class} diagnosis={'ok' if r.diagnosis_ok else 'WRONG'} "
                  f"outcome={'ok' if r.outcome_ok else 'WRONG'} fix={r.time_to_fix_s}s tokens={r.tokens}")
            runs.append(r)
    asyncio.run(chaos.reset())

    csv_path, md_path = a.out / f"eval-{stamp}.csv", a.out / f"eval-{stamp}.md"
    with csv_path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[x.name for x in fields(Run)])
        w.writeheader()
        w.writerows(asdict(r) for r in runs)
    table = markdown(summarize(runs), a.approve)
    md_path.write_text(f"# Devon eval {stamp}\n\n{table}\n")
    print(f"\n{table}\n\nwrote {csv_path} and {md_path}")


if __name__ == "__main__":
    main()
