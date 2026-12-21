"""The narrated end-to-end demo, shown in the terminal next to the scoreboard and Telegram.

Acts: (1) NoTrust: a fault, a diagnosis, a sandboxed fix, a Telegram approval, verify, resolved.
(2) A harder, cascading fault. (3) Trust mode: several faults fixed without a tap.

It never approves anything itself: the human taps Approve and sends /trust in Telegram, and the
script waits. With --marks it logs which stretches are machine work (sped up in the edited video).

  uv run python demo/story.py [--marks FILE] [--skip-trust]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request

API = "http://localhost:8088"
FINAL = {"RESOLVED", "ESCALATED", "DROPPED"}
B, D, G, Y, C, R, X = "\033[1m", "\033[2m", "\033[32m", "\033[33m", "\033[36m", "\033[31m", "\033[0m"
marks_file = None


def mark(speed: float, label: str) -> None:
    """From now on the edited video plays at `speed` (1 = real time)."""
    if marks_file:
        with open(marks_file, "a") as f:
            f.write(f"{time.time():.2f} {speed} {label}\n")


def get(path: str):
    with urllib.request.urlopen(API + path, timeout=10) as r:
        return json.load(r)


def incidents(after: int) -> list[dict]:
    try:
        return sorted((i for i in get("/api/incidents")["incidents"] if i["id"] > after), key=lambda i: i["id"])
    except Exception:
        return []


def last_id() -> int:
    return max((i["id"] for i in incidents(0)), default=0)


def screen(title: str, *lines: str) -> None:
    print("\033[2J\033[H", end="")
    print(f"{C}{B}{title}{X}\n")
    for ln in lines:
        print(ln)
    sys.stdout.flush()


def say(*lines: str) -> None:
    for ln in lines:
        print(ln)
    sys.stdout.flush()


def pause(s: float) -> None:
    time.sleep(s)


def wait(pred, timeout: float, every: float = 2.0):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(every)
    return None


def inject(*names: str) -> None:
    for n in names:
        out = subprocess.run(["uv", "run", "devon-chaos", "inject", n], capture_output=True, text=True)
        line = (out.stdout.strip().splitlines() or [out.stderr.strip()])[-1]
        say(f"{D}$ devon-chaos inject {n}{X}", f"{D}  {line.split('->')[0].strip()[:70]}{X}")


def follow(after: int, workload_hint: str = "") -> dict | None:
    """Narrate the incidents opened after `after` until they're all finished. Returns the main one."""
    t0 = time.time()
    mark(4, "detecting")
    first = wait(lambda: incidents(after), 300)
    if not first:
        say(f"{R}No incident within 5 minutes.{X}")
        return None
    mark(1, "detected")
    say("", f"{G}● Detected in {int(time.time() - t0)}s{X}: {first[0]['workload']}: {first[0]['title'][:60]}")
    pause(4)
    mark(4, "investigating")
    say(f"{D}  Collecting evidence: pods, events, logs, commits, ArgoCD, metrics…{X}")
    shown_fix, approvals = set(), set()
    main = None
    while True:
        incs = incidents(after)
        live = [i for i in incs if i["state"] not in FINAL]
        for i in incs:
            if i["state"] in ("FIX_PROPOSED", "AWAITING_APPROVAL", "APPLYING", "VERIFYING", "RESOLVED") and i["id"] not in shown_fix \
                    and i.get("root_cause"):
                shown_fix.add(i["id"])
                main = main or i
                mark(1, f"diagnosis #{i['id']}")
                say("", f"{B}Root cause (#{i['id']} {i['workload']}){X}, confidence {int((i.get('confidence') or 0) * 100)}%:",
                    f"  {i['root_cause'][:230]}",
                    f"{B}Fix:{X} {(i.get('fix_title') or '')[:90]}",
                    f"{D}  Checked first: allowlist · kustomize · schema · server dry-run · policy · sandbox{X}")
                pause(6)
                mark(4, "after diagnosis")
            if i["state"] == "AWAITING_APPROVAL" and i["id"] not in approvals:
                approvals.add(i["id"])
                mark(1, f"approval #{i['id']}")
                what = f"to merge PR #{i['pr_url'].rsplit('/', 1)[-1]}" if i.get("pr_url") else "to run the fix"
                say("", f"{Y}{B}👉  Tap ✅ Approve in Telegram{X}{Y}  {what}{X}")
                wait(lambda: next((x for x in incidents(after) if x["id"] == i["id"] and x["state"] != "AWAITING_APPROVAL"), None), 900)
                j = next((x for x in incidents(after) if x["id"] == i["id"]), i)
                say(f"{G}  ✓ {j.get('approver') or 'decided'}{X} → merging, ArgoCD syncs, then Devon watches the app")
                pause(3)
                mark(4, "applying")
        if incs and not live:
            break
        time.sleep(2)
    mark(1, "finished")
    for i in incidents(after):
        if i["state"] == "RESOLVED":
            say(f"{G}{B}✅ #{i['id']} {i['workload']} resolved in {int(i.get('duration') or 0)}s{X}"
                f"{' · applied by Devon in Trust mode' if i.get('approver') == 'devon (trust)' else ''}")
        elif i["state"] == "ESCALATED":
            say(f"{Y}⚠  #{i['id']} {i['workload']} escalated to a human:{X} {(i.get('escalate_reason') or i['title'])[:140]}")
        else:
            say(f"{D}·  #{i['id']} {i['workload']}: dropped ({i['title'][:70]}){X}")
    return main


def settle(seconds: int = 25) -> None:
    """Let pods and signals calm down so the next act starts clean."""
    mark(8, "settling")
    time.sleep(seconds)
    wait(lambda: not [i for i in incidents(0) if i["state"] not in FINAL], 300)
    mark(1, "settled")


def act_intro() -> None:
    mark(1, "intro")
    screen("Devon · an AI on-call engineer for Kubernetes",
           "Detect → diagnose → fix through a reviewed GitOps PR",
           "→ verify → or roll back and escalate.", "",
           f"{D}All live: a kind cluster, ArgoCD, Prometheus, an LLM on Groq,{X}",
           f"{D}GitHub PRs, and this Telegram group.{X}", "",
           "Left: Devon's scoreboard.  Above: the team's Telegram.")
    pause(10)


def act_notrust() -> None:
    screen("1/3 · Human in the loop  (NoTrust mode)",
           "A teammate tightens the api's memory limit",
           "\"to free node capacity\". It's below what the api uses.", "")
    pause(3)
    after = last_id()
    inject("oom-limit")
    follow(after)
    say("", f"{D}Postmortem committed to the repo under runbooks/.{X}")
    pause(6)


def act_cascade() -> None:
    screen("2/3 · A harder one: cause, symptom and fix in different places",
           "A tidy-up commit renames redis's port. Every pod stays",
           "green, but the api can't reach redis and the site fails.", "")
    pause(3)
    after = last_id()
    inject("port-rename")
    follow(after)
    say("", f"{D}One commit, three symptoms (redis, api, frontend), one fix.{X}",
        f"{D}Reverting the redis Deployment is outside Devon's allowlist,{X}",
        f"{D}so it fixed the Service that points at the port instead.{X}")
    pause(8)


def act_trust() -> bool:
    screen("3/3 · Trust mode",
           "Devon merges low-risk, high-confidence fixes on its own:",
           "rate-limited, written to the PR and postmortem, and",
           "switched on and off by approvers in Telegram.", "",
           f"{Y}{B}👉  Send /trust in the Telegram group{X}")
    mark(1, "await trust")
    if not wait(lambda: get("/api/mode").get("mode") == "trust", 300):
        say(f"{D}Trust mode not switched on; skipping this act.{X}")
        return False
    say(f"{G}  ✓ Trust mode on{X}", "", "Three things break at once:")
    pause(3)
    after = last_id()
    inject("oom-limit", "frontend-bad-image", "redis-bad-image")
    follow(after)
    pause(6)
    return True


def act_outro(trusted: bool) -> None:
    if trusted:
        screen("Back to NoTrust", f"{Y}{B}👉  Send /notrust in the Telegram group{X}")
        mark(1, "await notrust")
        wait(lambda: get("/api/mode").get("mode") == "notrust", 120)
    incs = [i for i in incidents(0) if i["state"] == "RESOLVED"]
    avg = int(sum(i.get("duration") or 0 for i in incs) / len(incs)) if incs else 0
    tokens = sum(i.get("tokens") or 0 for i in incidents(0))
    mark(1, "outro")
    screen("Devon",
           f"{G}{B}{len(incs)} incidents resolved{X}, {avg}s on average from detection to verified fix,",
           f"{tokens:,} LLM tokens in total.", "",
           f"{D}The model only reads (its own read-only identity). Fixes go through a PR,{X}",
           f"{D}a deterministic allowlist, a server dry-run and a sandbox. Bad fixes are{X}",
           f"{D}reverted automatically. Humans approve, or set Trust, from Telegram.{X}")
    pause(12)


def main() -> None:
    global marks_file
    ap = argparse.ArgumentParser()
    ap.add_argument("--marks")
    ap.add_argument("--skip-trust", action="store_true")
    a = ap.parse_args()
    marks_file = a.marks
    act_intro()
    act_notrust()
    settle()
    act_cascade()
    settle()
    trusted = False if a.skip_trust else act_trust()
    act_outro(trusted)
    mark(1, "end")


if __name__ == "__main__":
    main()
