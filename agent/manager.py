"""Incident manager: owns the state machine and drives each incident through
detect -> triage -> investigate -> fix -> approve -> apply -> verify -> resolve | roll back | escalate."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from datetime import datetime, timezone

from agent.actions import Actor, action_scope, check as check_actions, describe
from agent.ask import ask
from agent.complexity import Assessment, confidence, describe_assessment, describe_scores, manifest_assessment
from agent import review, second_opinion
from agent.config import Settings
from agent.evidence import COMMIT_LOOKBACK_S, collect as collect_evidence
from agent.gate.validate import Gate
from agent.githost.github import GitHost
from agent.gitrepo import GitRepo
from agent.ingest.detectors import scan
from agent.kube import Kube
from agent.llm import prompts
from agent.memory import Memory
from agent.llm.client import LLM, LLMError, Usage
from agent.notify.base import Notifier
from agent.signals import SEVERITY_ORDER, Signal
from agent.store import TERMINAL, Store
from agent.tools.registry import ToolRegistry
from agent.trust import AUTO_APPROVER, action_approval_reason, approval_reason
from agent.verify import Verifier

log = logging.getLogger("devon.manager")
APPROVAL_TIMEOUT_S = 1800
ESCALATED_QUIET_S = 300  # an escalated problem that keeps signalling stays with its incident
SIGNAL_DEDUP_S = 60
ERROR_RETRY_S = 120  # after an escalation caused by Devon itself (model down, crash), try again after this


def sim_check(gate: dict | None) -> dict | None:
    return next((c for c in (gate or {}).get("checks") or [] if c.get("name") == "simulation"), None)


def commit_warning(d: dict) -> str:
    """Markdown added after the blamed commit when git doesn't back it."""
    check = d.get("commit_check") or {}
    return f"\n\n**Commit check {check['status']}:** {check['detail']}" if check.get("status") in ("failed", "unknown") else ""


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def namespace_level(workload: str) -> bool:
    """Incidents about a whole app or namespace rather than one workload: they echo workload incidents."""
    return workload.startswith(("argocd/", "alert/"))


class Escalate(Exception):
    pass



def incident_id(v) -> int | None:
    """An incident id as the model writes it: 2, "2" or "#2". Anything else is None."""
    v = str(v).strip().lstrip("#") if v is not None else ""
    return int(v) if v.isdigit() else None

class IncidentManager:
    def __init__(self, s: Settings, store: Store, llm: LLM, tools: ToolRegistry, repo: GitRepo, githost: GitHost,
                 gate: Gate, notifier: Notifier, kube: Kube, verifier: Verifier, web_url: str = "",
                 actor: Actor | None = None):
        self.s, self.store, self.llm, self.tools, self.repo = s, store, llm, tools, repo
        self.githost, self.gate, self.notifier, self.kube, self.verifier = githost, gate, notifier, kube, verifier
        self.web_url = web_url
        self.actor = actor  # devon-actor; loaded on first use, so a missing kubeconfig can't stop the agent
        self.mode = s.devon_mode  # live mode; each incident keeps the mode it was opened in
        self.memory = Memory(store)  # lessons from past incidents and the team's rules (agent/memory.py)
        try:
            if n := self.memory.backfill():
                log.info("memory: %d lessons from incidents handled before memory existed", n)
        except Exception as e:
            log.warning("memory backfill failed: %s", e)
        self.tasks: dict[int, asyncio.Task] = {}
        self.decisions: dict[int, asyncio.Future] = {}
        self._seen: dict[tuple, float] = {}
        self._closed_prs: set[int] = set()
        self._stale_prs: list[tuple[int, int]] = []
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ intake
    def emit(self, sig: Signal) -> None:
        """Sync entry point for detectors (must be called on the event loop)."""
        asyncio.get_running_loop().create_task(self.on_signal(sig))

    async def on_signal(self, sig: Signal) -> None:
        async with self._lock:
            inc = self.store.open_for_key(sig.key)
            if inc is None:
                last = self.store.last_closed_for_key(sig.key)
                if last and last["state"] == "ESCALATED" and self._muted_by(last, sig.symptom):
                    self._attach(last["id"], sig)  # same ongoing problem; a human owns it now
                    return
                if self._open_parent(last):
                    self._attach(last["id"], sig)  # still a downstream symptom of an open incident
                    return
                iid = self.store.create(sig.key, sig.namespace, sig.workload, sig.severity, sig.summary, mode=self.mode)
                self._attach(iid, sig)
                inc = self.store.get(iid)
                log.info("incident #%d opened: %s", iid, sig.summary)
                await self.notifier.update(inc, f"detected by {sig.source}: {sig.summary}")
                self.tasks[iid] = asyncio.create_task(self._run(iid), name=f"incident-{iid}")
            else:
                self._attach(inc["id"], sig)
                if SEVERITY_ORDER.get(sig.severity, 0) > SEVERITY_ORDER.get(inc["severity"] or "", 0):
                    self.store.update(inc["id"], severity=sig.severity)

    def _muted_by(self, last: dict, symptom: str) -> bool:
        """Does an escalated incident absorb this signal? One a human owns does while it keeps signalling.
        One that failed for Devon's own reasons (model down, agent error) only briefly, so the problem is
        investigated again instead of being muted until a restart."""
        if last.get("outcome") == "error":
            return time.time() - (last.get("resolved") or 0) < ERROR_RETRY_S
        return self._still_noisy(last["id"], symptom)

    def _still_noisy(self, iid: int, symptom: str | None = None) -> bool:
        """True while the escalated problem keeps signalling. With `symptom`, only if that symptom is
        part of the escalated problem: a different symptom is a new fault and gets its own incident."""
        sigs = self.store.signals(iid, since=time.time() - ESCALATED_QUIET_S)
        if symptom is not None:
            return any(s["symptom"] == symptom for s in sigs)
        return bool(sigs)

    def _parent_active(self, parent: dict | None) -> bool:
        """A root-cause incident is still active while it is open, or escalated and still signalling
        (a human is on it; its downstream symptoms should stay quiet too)."""
        if not parent:
            return False
        if parent["state"] not in TERMINAL:
            return True
        return parent["state"] == "ESCALATED" and self._still_noisy(parent["id"])

    def _open_parent(self, last: dict | None) -> dict | None:
        if not last or last["state"] != "DROPPED":
            return None
        dup = incident_id((last.get("triage") or {}).get("duplicate_of"))
        parent = self.store.get(dup) if dup else None
        return parent if self._parent_active(parent) else None

    def _attach(self, iid: int, sig: Signal) -> None:
        # Not keyed on the summary: it carries counters ("failing (5x)", "Pending for 63s") that change
        # on every emission, which defeated the dedup and grew the table and this dict without bound.
        k = (iid, sig.source, sig.symptom)
        now = time.time()
        if now - self._seen.get(k, 0) < SIGNAL_DEDUP_S:
            return
        self._seen[k] = now
        if len(self._seen) > 2000:
            self._seen = {key: ts for key, ts in self._seen.items() if now - ts < SIGNAL_DEDUP_S}
        self.store.add_signal(iid, sig)

    def recover_after_restart(self) -> None:
        self._stale_prs: list[tuple[int, int]] = []
        for inc in self.store.open_incidents():
            # Closed as DROPPED, not ESCALATED: an escalation mutes later signals for the
            # workload, and a restart must not hide problems that are still happening.
            note = "agent restarted; re-detected if still failing"
            if inc.get("merge_sha"):
                note += f". Fix {inc['merge_sha'][:8]} was merged but not verified: check it, revert by hand if needed"
            elif inc.get("pr_number"):
                self._stale_prs.append((inc["id"], inc["pr_number"]))
                note += f". PR #{inc['pr_number']} closed: approving it now would merge an unverified fix"
            self.store.transition(inc["id"], "DROPPED", note)

    async def close_stale_prs(self) -> None:
        """PRs whose incidents were dropped by a restart. Left open, someone could merge one by hand,
        unverified, and re-detection would open a duplicate."""
        for iid, number in getattr(self, "_stale_prs", []):
            await self._close_pr(iid, number, "Closed by Devon: the agent restarted before this fix was approved. "
                                              "If the problem is still there, Devon opens a new PR.")
        self._stale_prs = []

    async def _close_pr(self, iid: int, number: int, why: str) -> None:
        if number in self._closed_prs:
            return
        try:
            await self.githost.close_pr(number, why)
            self._closed_prs.add(number)
        except Exception as e:
            log.warning("#%d: could not close PR #%d: %s", iid, number, e)

    # ------------------------------------------------------------- mode (kill switch)
    # ----------------------------------------------------------------- memory
    def _learn_rejection(self, iid: int, who: str, reason: str, what: str) -> None:
        """A rejection with a reason is a team rule from now on, not only feedback for this incident."""
        if not reason or reason == "no reason given":
            return
        inc = self.store.get(iid)
        try:
            self.memory.add_rule(f"{reason} (said when rejecting '{what}' on {inc['workload']}, incident #{iid})",
                                 who, inc["namespace"] or "", source="rejection", incident_id=iid)
        except Exception as e:
            log.warning("#%d: could not save the rule: %s", iid, e)

    async def remember(self, text: str, who: str) -> str:
        text = (text or "").strip()
        if not text:
            return "usage: /remember <a rule Devon should follow, e.g. 'never scale redis above 1 replica'>"
        rid = self.memory.add_rule(text, who)
        return f"🧠 Rule {rid} saved: Devon will follow it in every investigation. /forget {rid} to drop it."

    async def forget(self, rule_id: str, who: str) -> str:
        try:
            n = int(str(rule_id).strip().lstrip("#"))
        except ValueError:
            return "usage: /forget <rule number from /rules>"
        return f"Rule {n} dropped (by {who})." if self.memory.forget_rule(n) else f"No active rule {n}."

    def rules_text(self) -> str:
        rules = self.memory.rules()
        if not rules:
            return "No team rules yet. Approvers add them with /remember <rule>; rejecting a fix with a reason adds one too."
        return "🧠 Team rules Devon follows:\n" + "\n".join(f"{r['id']}. {r['text']} ({r['who']})" for r in rules)

    async def set_mode(self, mode: str, who: str) -> str:
        """Switch Trust mode at runtime. New incidents take the new mode; an open Trust incident falls
        back to a human the moment Trust is switched off (agent/trust.py checks the live mode)."""
        mode = (mode or "").strip().lower()
        if mode not in ("trust", "notrust"):
            return f"unknown mode {mode!r}: use trust or notrust"
        if mode == self.mode:
            return f"already in {'Trust' if mode == 'trust' else 'NoTrust'} mode"
        self.mode = mode
        text = ("🟢 Trust mode ON: Devon may apply simple, high-confidence fixes that pass policy."
                if mode == "trust" else "🔒 NoTrust mode: a human approves every fix.")
        log.info("mode -> %s (by %s)", mode, who)
        await self.notifier.announce(f"{text} (switched by {who})")
        return f"{'Trust' if mode == 'trust' else 'NoTrust'} mode on"

    # ------------------------------------------------------------- approvals
    @staticmethod
    def _reserved(who: str) -> str | None:
        """The web page sends the approver's name as text. Devon's own name there would record a human
        decision as an automatic one: in the PR comment, the postmortem and the hourly Trust limit."""
        if str(who or "").strip().casefold() == AUTO_APPROVER:
            return f"'{AUTO_APPROVER}' is Devon's own name for automatic fixes; use yours"
        return None

    async def approve(self, iid: int, who: str) -> str:
        if refused := self._reserved(who):
            return refused
        fut = self.decisions.get(iid)
        inc = self.store.get(iid)
        if not inc or not fut or fut.done():
            return f"incident #{iid} is not awaiting approval ({inc['state'] if inc else 'unknown'})"
        fut.set_result(("approve", who, ""))
        action_only = inc.get("actions") and not (inc.get("fix") or {}).get("new_files")
        return f"approved by {who}; {'running the cluster action' if action_only else 'merging'}"

    async def reject(self, iid: int, who: str, reason: str) -> str:
        if refused := self._reserved(who):
            return refused
        fut = self.decisions.get(iid)
        if not fut or fut.done():
            return f"incident #{iid} is not awaiting approval"
        fut.set_result(("reject", who, reason or "no reason given"))
        return f"rejected by {who}; re-investigating with your feedback"

    async def explain(self, iid: int) -> str:
        inc = self.store.get(iid)
        if not inc:
            return "unknown incident"
        data = {k: inc.get(k) for k in ("workload", "state", "diagnosis", "fix")}
        data["gate"] = {k: (inc.get("gate") or {}).get(k) for k in ("checks", "blast_radius", "diff")}
        try:
            return await self.llm.text(prompts.EXPLAIN, json.dumps(data, indent=1)[:12000])
        except LLMError as e:
            return f"could not generate an explanation: {e}"

    async def ask(self, question: str) -> dict:
        """Answer a question from the incident history (agent/ask.py). Read-only."""
        return await ask(self.llm, self.store, question)

    # ----------------------------------------------------------- state machine
    async def _to(self, iid: int, state: str, note: str = "", notify: bool = True) -> dict:
        self.store.transition(iid, state, note)
        inc = self.store.get(iid)
        log.info("#%d -> %s %s", iid, state, note)
        if notify and note:
            await self.notifier.update(inc, f"{state.lower().replace('_', ' ')}: {note}")
        return inc

    async def _run(self, iid: int) -> None:
        usage = Usage()
        try:
            await self._pipeline(iid, usage)
        except Escalate as e:
            await self._escalate(iid, str(e))
        except LLMError as e:
            self.store.update(iid, outcome="error")  # Devon's failure, not the problem's: retried later
            await self._escalate(iid, f"LLM unavailable: {e}")
        except Exception as e:
            log.exception("incident #%d crashed", iid)
            self.store.update(iid, outcome="error")
            await self._escalate(iid, f"agent error: {type(e).__name__}: {e}")
        finally:
            self.store.add_usage(iid, usage.tokens, usage.ms, usage.calls)
            self.decisions.pop(iid, None)
            self.tasks.pop(iid, None)
            try:
                if lesson := self.memory.record(iid):
                    self.store.add_step(iid, "memory", "lesson saved", json.dumps(lesson)[:2000])
            except Exception as e:  # memory must never break incident handling
                log.warning("#%d: could not save the lesson: %s", iid, e)

    async def _escalate(self, iid: int, note: str) -> None:
        inc = self.store.get(iid)
        # An open PR for a fix nobody approved must not stay mergeable after Devon hands the incident over.
        if inc and inc.get("pr_number") and not inc.get("merge_sha"):
            await self._close_pr(iid, inc["pr_number"], f"Closed by Devon: incident #{iid} was escalated: {note[:500]}")
        await self._to(iid, "ESCALATED", note)

    async def _pipeline(self, iid: int, usage: Usage) -> None:
        await asyncio.sleep(self.s.debounce_s)
        inc = self.store.get(iid)

        # Triage is deterministic: is it still happening after the debounce? (No LLM call.)
        if not await self._still_happening(inc):
            await self._to(iid, "DROPPED", "recovered by itself before triage", notify=False)
            return
        await self._to(iid, "TRIAGED", f"still failing after {self.s.debounce_s}s", notify=False)
        # "ArgoCD app Degraded" or an alert that names no object (TargetDown) just echoes a broken
        # workload in that namespace; if one is already being handled, don't spend model calls on the echo.
        if namespace_level(inc["workload"]):
            root = next((o for o in self.store.open_incidents()
                         if o["id"] != iid and o["namespace"] == inc["namespace"] and not namespace_level(o["workload"])), None)
            if root:
                await self._to(iid, "DROPPED", f"namespace-level symptom of incident #{root['id']}", notify=False)
                self.store.update(iid, triage={"duplicate_of": root["id"]})
                return

        feedback, attempt = "", 0
        # An objection from the reviewers (MULTI_AGENT) buys one more investigation on top of the usual
        # attempts, so a needless objection can't use up the last one. Only once per incident.
        while attempt < self.s.max_fix_attempts + bool(self._sent_back(iid)):
            attempt += 1
            self.store.update(iid, attempts=attempt, second_opinion=None, review=None)
            # One model call: triage verdict + diagnosis + first fix proposal.
            diagnosis, old_files, base, pack = await self._investigate(iid, feedback, usage)
            dup = incident_id(diagnosis.get("duplicate_of"))
            if dup and dup != iid and self._parent_active(self.store.get(dup)):
                await self._to(iid, "DROPPED", f"downstream symptom of incident #{dup}")
                return
            if diagnosis.get("actionable") is False:
                checked = await self._review(iid, diagnosis, "Ignore this incident: it is not a real problem or has recovered.",
                                             pack, usage, closing="Devon wants to ignore it")
                if again := await self._send_back(iid, diagnosis, checked):
                    feedback = again
                    continue
                if checked and checked["result"] == "disagreed":
                    raise Escalate(f"Devon found nothing to fix ({diagnosis.get('root_cause') or 'no reason given'}), but "
                                   f"other agents disagree: {checked['reason']}")
                await self._to(iid, "DROPPED", f"not actionable: {diagnosis.get('root_cause', '')}", notify=False)
                return
            # Cluster actions the model proposed (agent/actions.py decides whether they may run).
            proposed = diagnosis.get("actions") if self.s.actions_enabled else None
            proposed = proposed if isinstance(proposed, list) else []
            no_manifest_fix = diagnosis.get("fix_class") in (None, "none")
            if diagnosis["confidence"] is None:
                raise Escalate(f"{diagnosis.get('root_cause') or 'No root cause given.'} Needs a human: the model "
                               "gave no valid diagnosis confidence.")
            low_confidence = diagnosis["confidence"] < self.s.min_confidence
            if proposed and no_manifest_fix and not diagnosis.get("escalate_reason") and not low_confidence:
                # Runtime-state problem: nothing to change in git, so no PR.
                feedback = await self._action_fix(iid, diagnosis, proposed, pack, usage)
                if feedback is None:
                    return
                continue
            if no_manifest_fix or diagnosis.get("escalate_reason") or low_confidence:
                reason = diagnosis.get("escalate_reason") or (
                    f"confidence {diagnosis.get('confidence')} below {self.s.min_confidence}"
                    if low_confidence else "no safe config fix")
                checked = await self._review(iid, diagnosis, f"No fix: hand the incident to an engineer. Reason: {reason}",
                                             pack, usage, closing="Devon wants to hand it to an engineer")
                if again := await self._send_back(iid, diagnosis, checked):
                    feedback = again
                    continue
                views = f". Extra review: {review.summary(checked)}" if checked and checked["result"] != "agreed" else ""
                raise Escalate(f"{diagnosis.get('root_cause', '')} Needs a human: {reason}{views}")
            if self.store.prs_since(time.time() - 3600) >= self.s.max_prs_per_hour:
                raise Escalate(f"PR rate limit reached ({self.s.max_prs_per_hour}/hour). Diagnosis: {diagnosis.get('root_cause')}")

            # Manifest fix plus actions: the actions are listed in the PR and run after ArgoCD syncs it.
            plan: list[dict] = []
            if proposed:
                plan, problems, _ = await self._plan_actions(self.store.get(iid), proposed)
                if problems:
                    self.store.add_step(iid, "action", "refused", "\n".join(problems))
                    feedback = f"The cluster actions you proposed were refused: {'; '.join(problems)[:1500]}"
                    continue
                self._action_limit(diagnosis)
            self.store.update(iid, actions={"steps": plan, "results": []} if plan else None)

            fix, gate = await self._propose_fix(iid, diagnosis, old_files, usage, base)
            if fix is None:
                feedback = self._gate_feedback(gate)
                continue

            def trust_check() -> str | None:
                auto = self.store.auto_applied_since(time.time() - 3600, AUTO_APPROVER)
                return approval_reason(self.s, self.mode, self.store.get(iid), diagnosis, fix, gate, auto)
            # Only a "simple" fix passes trust_check; every other level already needs a human. Asked before
            # the PR exists, so nobody closes or merges it while the call runs.
            why = None
            diff = gate.get("diff") or ""
            does = f"{fix['title']}\n{diff}" + "".join(f"\nThen {describe(s)}: {s.get('reason') or ''}" for s in plan)
            checked = await self._review(iid, diagnosis, does, pack, usage, level=(fix.get("assessment") or {}).get("level"), diff=diff)
            if again := await self._send_back(iid, diagnosis, checked):
                feedback = again
                continue
            if checked:
                why = self._not_confirmed(checked)
            elif self.store.get(iid)["mode"] == "trust" and trust_check() is None:
                why = await self._second_opinion(iid, diagnosis, pack, usage)

            branch = f"devon/incident-{iid}-{attempt}"
            message = f"{fix['title']}\n\nIncident #{iid}: {diagnosis.get('root_cause', '')}"
            head_sha = await self.repo.commit_branch(branch, fix["new_files"], message, base)
            number, url = await self.githost.open_pr(branch, fix["title"], self._pr_body(iid, diagnosis, fix, gate, plan))
            self.store.update(iid, pr_number=number, pr_url=url)
            inc = self.store.get(iid)
            if inc["mode"] == "trust":
                # Time has passed since the gate ran: the manifests, the mode or the hourly count may have changed.
                why = why or trust_check() or await self._manifests_moved(base, fix["new_files"]) or trust_check()
                self.store.update(iid, trust_reason=why)
                if why is None:
                    # No await before APPLYING is recorded, so parallel incidents can't exceed the hourly limit.
                    self.store.update(iid, approver=AUTO_APPROVER)
                    await self._apply_and_verify(iid, number, fix, head_sha, "applied automatically in Trust mode; ", proposed)
                    return
            inc = await self._to(iid, "AWAITING_APPROVAL", f"PR #{number} opened", notify=False)
            fut = asyncio.get_running_loop().create_future()
            self.decisions[iid] = fut
            await self.notifier.request_approval(inc)
            try:
                decision, who, reason = await asyncio.wait_for(fut, APPROVAL_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise Escalate(f"no decision on PR #{number} within {APPROVAL_TIMEOUT_S // 60} min")
            if decision == "reject":
                self.store.update(iid, approver=who, reject_reason=reason)
                self._learn_rejection(iid, who, reason, fix.get("title") or "the fix")
                await self._close_pr(iid, number, f"Rejected by {who}: {reason}")
                feedback = f"A human rejected the previous fix ({fix['title']}). Their reason: {reason}"
                await self._to(iid, "INVESTIGATING", f"rejected by {who}: {reason}")
                continue
            self.store.update(iid, approver=who)
            await self._apply_and_verify(iid, number, fix, head_sha, actions=proposed)
            return
        raise Escalate(f"no acceptable fix after {self.s.max_fix_attempts} attempts")

    async def _still_happening(self, inc: dict) -> bool:
        recent = [s for s in self.store.signals(inc["id"], since=time.time() - 90) if s["source"] in ("probe", "logs", "alert")]
        if recent:
            return True
        current = await asyncio.to_thread(scan, self.kube, [inc["namespace"]] if inc["namespace"] else self.s.watch_namespaces,
                                          self.s.argocd_namespace, self.s.argocd_app, inc["workload"])
        # Events count as "still happening" only if they happened since the debounce started. The
        # detectors keep events for 180s, so a probe that failed once during a normal rollout would
        # otherwise turn into an investigation and a needless PR.
        fresh_since = time.time() - self.s.debounce_s - 15
        return any(not s.obj or s.ts >= fresh_since for s in current)

    def _signal_digest(self, iid: int, limit: int = 15) -> str:
        sigs = self.store.signals(iid)
        lines, seen = [], set()
        for s in sigs[-60:]:
            k = (s["source"], s["symptom"])
            if k in seen:
                continue
            seen.add(k)
            lines.append(f"- [{s['source']}] {s['symptom']}: {s['summary']} | {' / '.join(s['evidence'][:2])}")
        return "\n".join(lines[-limit:])

    async def _investigate(self, iid: int, feedback: str, usage: Usage) -> tuple[dict, dict[str, str], str, str]:
        """Collect the evidence pack (no LLM), then one model call for triage + diagnosis + fix."""
        inc = await self._to(iid, "INVESTIGATING", "", notify=False)
        await self.notifier.update(inc, "collecting evidence and investigating…")

        async def on_step(name: str, args: str, result: str) -> None:
            self.store.add_step(iid, "tool", name, f"{args}\n---\n{result[:1500]}")

        base = await self.repo.sync()
        others = [o for o in self.store.open_incidents() if o["id"] != iid]
        pack, old_files = await collect_evidence(inc, self.tools, self.kube, self.repo, self.s.gitops_apps_path,
                                                 self._signal_digest(iid), others, on_step)
        user = pack  # `pack` stays pure evidence: the blind second opinion must not see Devon's earlier answers
        symptoms = {s["symptom"] for s in self.store.signals(iid)}
        recalled: list[int] = []
        try:
            memory, recalled = self.memory.evidence(inc["namespace"], inc["workload"], symptoms, set(old_files), exclude=iid)
        except Exception as e:
            memory = ""
            log.warning("#%d: memory recall failed: %s", iid, e)
        if memory:
            user += "\n\n" + memory
            self.store.add_step(iid, "memory", "recalled " + (", ".join(f"#{i}" for i in recalled) or "team rules"), memory[:2000])
        if feedback:
            user += f"\n\n## IMPORTANT, from the previous attempt\n{feedback}"
        self.store.add_step(iid, "evidence", "pack", f"{len(user)} chars, {len(old_files)} manifest files")
        prompt = prompts.INVESTIGATE_AND_FIX_ACTIONS if self.s.actions_enabled else prompts.INVESTIGATE_AND_FIX
        result = await self.llm.run_tools(prompt, user, self.tools, self.s.max_tool_calls, usage, on_step)
        triage = {k: result.get(k) for k in ("actionable", "duplicate_of", "severity")}
        diagnosis = {k: v for k, v in result.items() if k != "fix"}
        diagnosis["confidence"] = confidence(result.get("confidence"))
        diagnosis["proposed_fix"] = result["fix"] if isinstance(result.get("fix"), dict) else {}
        # From git, never from the model: naming the wrong person would be worse than naming nobody.
        diagnosis["suspect_author"] = await self.repo.commit_author(diagnosis.get("suspect_commit"))
        # Checked in git too: a commit that can't be the cause is shown to the approver and never auto-applied.
        diagnosis["commit_check"] = await self.repo.check_suspect(base, diagnosis.get("suspect_commit"), old_files, inc["created"])
        diagnosis["recalled"] = recalled  # past incidents Devon's memory put in front of the model
        self.store.update(iid, triage=triage, severity=result.get("severity") or inc["severity"],
                          diagnosis={k: v for k, v in diagnosis.items() if k != "proposed_fix"})
        self.store.add_step(iid, "diagnosis", "investigate+fix", json.dumps(result)[:4000])
        if check := diagnosis["commit_check"]:
            self.store.add_step(iid, "commit_check", check["status"], check["detail"])
        return diagnosis, old_files, base, pack

    async def _manifests_moved(self, base: str, files: dict[str, str]) -> str | None:
        """Why the gate's result may no longer hold: someone changed this workload's manifests (or a
        kustomization) after the revision the fix was built on. Other workloads don't matter."""
        try:
            changed = await self.repo.changed_since(base, self.s.gitops_apps_path)
        except Exception as e:
            return f"could not check whether the manifests changed ({type(e).__name__})"
        dirs = {p.rpartition("/")[0] for p in files}
        moved = [p for p in changed if p.rpartition("/")[0] in dirs or p.endswith(("kustomization.yaml", "kustomization.yml"))]
        return f"the manifests changed while Devon was working on the fix ({', '.join(moved[:3])})" if moved else None

    async def _second_opinion(self, iid: int, diagnosis: dict, pack: str, usage: Usage,
                              steps: list[dict] | None = None) -> str | None:
        """Why the blind second opinion doesn't back this fix, or None if it does (or is switched off)."""
        if not self.s.trust_second_opinion:
            return None
        opinion = await second_opinion.ask(self.llm, pack, diagnosis, usage, steps)
        self.store.update(iid, second_opinion=opinion)
        self.store.add_step(iid, "second_opinion", opinion["result"], json.dumps(opinion)[:2000])
        return opinion["reason"]

    # ------------------------------------------------- extra agents (agent/review.py)
    async def _review(self, iid: int, diagnosis: dict, plan: str, pack: str, usage: Usage, level: str | None = None,
                      closing: str = "", steps: list[dict] | None = None, stuck_pod: bool = False, diff: str = "") -> dict | None:
        """Two more agents check the answer to an important incident. None when it isn't one, or MULTI_AGENT is off."""
        if not self.s.multi_agent:
            return None
        try:
            failed = self.memory.failed_fixes(diagnosis.get("recalled") or [])
        except Exception as e:
            log.warning("#%d: could not read past failures: %s", iid, e)
            failed = []
        why = review.reasons(level, self.store.get(iid)["attempts"], failed, closing)
        if not why:
            return None
        self.store.add_step(iid, "review", "started", "; ".join(why))
        result = await review.run(self.llm, self.tools, pack, diagnosis, plan, why, usage, steps, stuck_pod, diff)
        result["again"] = self._sent_back(iid)
        self.store.update(iid, review=result, second_opinion=result["blind"])
        self.store.add_step(iid, "review", result["result"], json.dumps(result))
        return result

    def _sent_back(self, iid: int) -> bool:
        return any(s["kind"] == "review" and s["name"] == "sent back" for s in self.store.steps(iid))

    async def _send_back(self, iid: int, diagnosis: dict, checked: dict | None) -> str | None:
        """Feedback for one more investigation if the reviewers object, once per incident. After that a person decides."""
        if not checked or checked["result"] != "disagreed" or self._sent_back(iid):
            return None
        self.store.add_step(iid, "review", "sent back", checked["reason"])
        await self._to(iid, "INVESTIGATING", f"another agent objected, looking again: {checked['reason']}"[:500])
        return review.feedback(diagnosis, checked)

    @staticmethod
    def _not_confirmed(checked: dict) -> str | None:
        """Why Trust mode may not act on a reviewed fix, or None if both reviewers agreed."""
        return None if checked["result"] == "agreed" else f"the extra review was {review.summary(checked)}"

    async def _propose_fix(self, iid: int, diagnosis: dict, old_files: dict[str, str],
                           usage: Usage, base: str) -> tuple[dict | None, dict]:
        """Validate the fix from the combined call; only on a gate failure ask FIXER to correct it."""
        inc = self.store.get(iid)
        feedback, gate_res = "", {}
        for attempt in range(self.s.max_fix_attempts):
            fix = diagnosis.get("proposed_fix") if attempt == 0 else None
            corrected = not fix or not fix.get("files")
            if corrected:
                user = (f"Diagnosis:\n{json.dumps({k: v for k, v in diagnosis.items() if k != 'proposed_fix'}, indent=1)}\n\n"
                        "Current files:\n" + "\n".join(f"=== {p} ===\n{c}" for p, c in old_files.items()) +
                        (f"\n\nYour previous proposal failed validation:\n{feedback}\nFix that." if feedback else ""))
                fix = await self.llm.json(prompts.FIXER, user, smart=True, usage=usage)
            fix = dict(fix)
            fix.pop("assessment", None)  # never accept the model's complexity label
            fix["confidence"] = confidence(fix.get("confidence"))
            new_files = {}
            for f in fix.get("files") or []:
                if not isinstance(f, dict):
                    continue
                p, c = str(f.get("path") or ""), str(f.get("content") or "")
                if not c.endswith("\n"):
                    c += "\n"
                if p in old_files and old_files[p] == c:
                    continue
                if p in old_files or p.startswith(f"{self.s.gitops_apps_path}/network/"):
                    new_files[p] = c
            fix["new_files"] = new_files
            fix.setdefault("title", f"{inc['workload']}: fix {diagnosis.get('fix_class')}")
            signals = self.store.signals(iid)
            context = {"id": iid, "attempt": (inc.get("attempts") or 1) * 10 + attempt, "workload": inc["workload"],
                       "namespace": inc["namespace"], "fix_class": diagnosis.get("fix_class"),
                       "symptoms": {s["symptom"] for s in signals},
                       "observed": {s["symptom"] for s in signals if s["source"] in ("watch", "sweep")}}
            gate = await self.gate.run(self.repo.dir, {p: old_files.get(p) for p in new_files}, new_files, incident=context)
            gate_res = gate.to_dict()
            if gate.passed:
                retry = corrected or inc["attempts"] != 1
                mixed = bool(inc.get("actions"))
                restored = False
                if gate.scope and gate.scope.level == "simple" and len(new_files) == 1 and not (mixed or retry):
                    path, content = next(iter(new_files.items()))
                    if path in old_files:
                        restored = await self.repo.restores_previous(
                            base, diagnosis.get("suspect_commit"), path, old_files[path], content,
                            inc["created"], COMMIT_LOOKBACK_S)
                fix["assessment"] = asdict(manifest_assessment(gate.scope, len(new_files), mixed, retry, restored))
            self.store.update(iid, fix={k: v for k, v in fix.items() if k != "files"}, gate=gate_res)
            self.store.add_step(iid, "gate", "validation", json.dumps(gate.checks))
            if gate.passed:
                await self._to(iid, "FIX_PROPOSED", fix["title"], notify=False)
                return fix, gate_res
            feedback = "\n".join(f"{c['name']}: {c['detail']}" for c in gate.checks if not c["ok"])
            log.info("#%d gate failed (attempt %d): %s", iid, attempt + 1, feedback[:300])
            sim = sim_check(gate_res)
            if sim and not sim.get("ok"):
                self.store.add_step(iid, "simulation", "sandbox", sim.get("detail", ""))
                if sim.get("reproduced") is False:
                    # The broken state didn't break in the sandbox: the diagnosis is in doubt, not just the
                    # edit. Go back to the investigation instead of asking FIXER for another edit.
                    break
        return None, gate_res

    @staticmethod
    def _gate_feedback(gate: dict) -> str:
        """What the next investigation is told about a fix that didn't pass the gate."""
        sim = sim_check(gate)
        if sim and not sim.get("ok") and sim.get("reproduced") is False:
            return ("Your diagnosis could not be confirmed. Devon deployed the current manifests into a sandbox and "
                    f"the problem did NOT appear: {sim.get('detail', '')[:800]}. Re-check the evidence: the cause may be "
                    "something the manifests don't show (runtime state, a different workload or commit). If you can't "
                    "find a config cause, set fix_class to none and escalate.")
        if sim and not sim.get("ok") and sim.get("reproduced"):
            return ("The problem reproduced in a sandbox, but your fix did NOT make it go away there: "
                    f"{sim.get('detail', '')[:800]}. Propose a different fix.")
        return f"Previous fix attempt failed validation: {json.dumps(gate.get('checks'))[:1500]}"

    # ---------------------------------------------------------- cluster actions
    def _get_actor(self) -> Actor:
        if self.actor is None:
            try:
                self.actor = Actor.from_kubeconfig(self.s.kubeconfig_actor)
            except Exception as e:
                raise Escalate(f"cluster actions are unavailable: could not load the devon-actor identity "
                               f"from {self.s.kubeconfig_actor.name} ({type(e).__name__})")
        return self.actor

    def _action_limit(self, diagnosis: dict) -> None:
        if self.store.actions_since(time.time() - 3600) >= self.s.max_actions_per_hour:
            raise Escalate(f"cluster action rate limit reached ({self.s.max_actions_per_hour}/hour). "
                           f"Diagnosis: {diagnosis.get('root_cause')}")

    async def _plan_actions(self, inc: dict, proposed: list) -> tuple[list[dict], list[str], Assessment | None]:
        """Validate and assess actions against one fresh snapshot of the namespace."""
        ns = inc["namespace"]
        try:
            pods, jobs = await asyncio.gather(asyncio.to_thread(self.kube.pods, ns), asyncio.to_thread(self.kube.jobs, ns))
        except Exception as e:
            return [], [f"could not read the current state of {ns}: {type(e).__name__}"], None
        steps, problems = check_actions(proposed, ns, self.s.watch_namespaces, pods, jobs, inc["workload"])
        scope = None if problems else action_scope(proposed, steps, pods, inc["workload"])
        return steps, problems, scope

    async def _execute_actions(self, iid: int, steps: list[dict]) -> None:
        """Run checked steps one by one. Each is a step on the incident; a refused delete escalates."""
        actor = self._get_actor()
        plan = (self.store.get(iid).get("actions") or {}).get("steps") or steps
        results = []
        for st in steps:
            try:
                outcome = await asyncio.to_thread(actor.run, st)
            except Exception as e:
                outcome = f"FAILED: {getattr(e, 'reason', None) or e}"
            results.append({**st, "outcome": outcome, "ts": time.time()})
            self.store.add_step(iid, "action", describe(st), f"{outcome}. Reason: {st.get('reason') or 'n/a'}")
            self.store.update(iid, actions={"steps": plan, "results": results})
            if outcome.startswith("FAILED"):
                raise Escalate(f"cluster action failed: {describe(st)}: {outcome[8:]}. Deletions already made are not undone.")

    async def _action_fix(self, iid: int, diagnosis: dict, proposed: list, pack: str, usage: Usage) -> str | None:
        """Fix by cluster actions alone. Returns feedback for another investigation, or None when the
        incident is finished (resolved; anything else raises Escalate)."""
        inc = self.store.get(iid)
        steps, problems, scope = await self._plan_actions(inc, proposed)
        if problems:
            self.store.add_step(iid, "action", "refused", "\n".join(problems))
            return f"The cluster actions you proposed were refused: {'; '.join(problems)[:1500]}"
        self._get_actor()  # fail before asking anyone, not after they approve
        what = "; ".join(describe(s) for s in steps[:5]) + (f" and {len(steps) - 5} more" if len(steps) > 5 else "")
        # Shaped like a manifest fix so the approval card and the scoreboard can show it.
        proposal = diagnosis["proposed_fix"]
        if scope.level == "simple" and (inc["attempts"] != 1 or diagnosis.get("suspect_commit") or proposal.get("files")):
            scope = Assessment("moderate", "A retry or a possible Git change needs review.")
        fix = {"title": f"{what} (cluster action, no PR)", "risk": proposal.get("risk") or "unknown",
               "confidence": confidence(proposal.get("confidence")), "assessment": asdict(scope),
               "summary": " ".join(dict.fromkeys(s["reason"] for s in steps if s.get("reason")))}
        self.store.update(iid, fix=fix, gate=None, actions={"steps": steps, "results": []})
        await self._to(iid, "FIX_PROPOSED", fix["title"], notify=False)

        checked = await self._review(iid, diagnosis, f"{what}\n{fix['summary']}", pack, usage, level=scope.level, steps=steps,
                                     stuck_pod=len(proposed) == 1 and proposed[0].get("type") == "delete_pod")
        if again := await self._send_back(iid, diagnosis, checked):
            return again

        inc, auto = self.store.get(iid), False
        if inc["mode"] == "trust":
            def trust_check() -> str | None:
                count = self.store.auto_applied_since(time.time() - 3600, AUTO_APPROVER)
                return action_approval_reason(self.s, self.mode, self.store.get(iid), diagnosis, count)
            why = trust_check()
            if why is None and (checked or self.s.trust_second_opinion):
                why = self._not_confirmed(checked) if checked else await self._second_opinion(iid, diagnosis, pack, usage, steps)
                # The cluster may have changed during the call, whatever the answer was.
                fresh, problems, now = await self._plan_actions(inc, proposed)
                if problems or [s["uid"] for s in fresh] != [s["uid"] for s in steps]:
                    gone = "; ".join(problems) or "the target was replaced"
                    await self._to(iid, "INVESTIGATING", f"proposed action no longer applies: {gone}"[:500])
                    return f"The cluster changed before the cluster action ({what}) ran: {gone}"[:1500]
                if now.level != "simple":
                    fix["assessment"] = asdict(now)
                    self.store.update(iid, fix=fix)
                why = why or trust_check()
            self.store.update(iid, trust_reason=why)
            auto = why is None
        who = AUTO_APPROVER
        if not auto:
            inc = await self._to(iid, "AWAITING_APPROVAL", f"cluster action proposed: {what}", notify=False)
            fut = asyncio.get_running_loop().create_future()
            self.decisions[iid] = fut
            await self.notifier.request_approval(inc)
            try:
                decision, who, reason = await asyncio.wait_for(fut, APPROVAL_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise Escalate(f"no decision on the cluster action ({what}) within {APPROVAL_TIMEOUT_S // 60} min")
            if decision == "reject":
                self.store.update(iid, approver=who, reject_reason=reason)
                self._learn_rejection(iid, who, reason, what)
                await self._to(iid, "INVESTIGATING", f"rejected by {who}: {reason}")
                return f"A human rejected the cluster action ({what}). Their reason: {reason}"
            # The cluster may have changed while we waited: check again, and run only what was approved.
            approved = {(s["kind"], s["uid"]) for s in steps}
            fresh, problems, _ = await self._plan_actions(inc, proposed)
            steps = [s for s in fresh if (s["kind"], s["uid"]) in approved]
            if problems or not steps:
                why = "; ".join(problems) or "the approved objects are gone"
                await self._to(iid, "INVESTIGATING", f"approved action no longer applies: {why}"[:500])
                return f"The cluster action ({what}) was approved, but the cluster changed before it ran: {why}"[:1500]
        self._action_limit(diagnosis)
        # No await between the limit checks and recording APPLYING, so parallel incidents can't exceed them.
        self.store.update(iid, approver=who)
        await self._to(iid, "APPLYING", f"{'applied automatically in Trust mode; ' if auto else ''}{what}")
        await self._execute_actions(iid, steps)
        inc = await self._to(iid, "VERIFYING", f"cluster action done; watching for {self.s.verify_window_s}s")
        ok, detail = await self.verifier.verify(inc, self.s.verify_window_s)
        if not ok:
            raise Escalate(f"the cluster action ({what}) did not resolve the problem, and there is nothing to revert. {detail}")
        inc = await self._to(iid, "RESOLVED", f"{detail}. Time to resolve: {int(time.time() - inc['created'])}s")
        self.store.update(iid, outcome="fixed")
        asyncio.create_task(self._postmortem(iid))
        return None

    async def _actions_after_merge(self, iid: int, proposed: list) -> None:
        """The actions listed in a merged PR. The rollout may already have replaced their targets, so
        whatever no longer passes the check is skipped (and recorded), and the fix is verified anyway."""
        inc = self.store.get(iid)
        approved = {(s["kind"], s["uid"]) for s in (inc.get("actions") or {}).get("steps") or []}
        fresh, problems, _ = await self._plan_actions(inc, proposed)
        steps = [s for s in fresh if (s["kind"], s["uid"]) in approved]
        if not steps:
            self.store.add_step(iid, "action", "skipped after merge", "; ".join(problems) or "the listed objects are gone")
            return
        try:
            await self._execute_actions(iid, steps)
        except Escalate as e:
            self.store.add_step(iid, "action", "failed after merge", str(e))
            await self.notifier.update(inc, f"{e} Verifying the merged fix anyway.")

    def _pr_body(self, iid: int, d: dict, fix: dict, gate: dict, plan: list[dict] | None = None) -> str:
        # Written before the Trust decision, so in Trust mode it must hold for both outcomes.
        how = ("Trust mode: applied automatically if it qualifies (Devon comments here when it does); "
               "otherwise approve or reject in Telegram." if self.store.get(iid)["mode"] == "trust"
               else "Approve or reject in Telegram.")
        seen = self.store.get(iid).get("review")
        extra = f"**Extra review:** {review.summary(seen)}\n\n" if seen else ""
        ev = "\n".join(f"- {e}" for e in d.get("evidence", [])[:6])
        checks = "\n".join(f"- {'✅' if c['ok'] else '❌'} **{c['name']}**: {c['detail'].splitlines()[0] if c['detail'] else ''}"
                           for c in gate.get("checks", []))
        blast = "\n".join(f"- {b}" for b in gate.get("blast_radius", []))
        link = f"\n\nIncident page: {self.web_url}/#incident-{iid}" if self.web_url else ""
        after = ("**After merge, Devon will:**\n" + "\n".join(f"- {describe(s)}: {s.get('reason') or ''}" for s in plan)
                 + "\n\n") if plan else ""
        return (f"## Incident #{iid}\n\n**Root cause:** {d.get('root_cause')}\n\n"
                f"**Suspect change:** `{d.get('suspect_commit') or 'n/a'}` {d.get('suspect_change') or ''}{commit_warning(d)}\n\n"
                f"**Evidence:**\n{ev}\n\n**Fix:** {fix.get('summary', '')} (risk: {fix.get('risk', '?')})\n\n"
                f"{extra}"
                f"**Validation gate:**\n{checks}\n\n**Blast radius:**\n{blast}\n\n{after}"
                f"**Complexity** · {describe_assessment(fix)}\n\n"
                f"**Model confidence** · {describe_scores(d, fix)}{link}\n\n---\nOpened by {self.s.name}. {how}")

    async def _apply_and_verify(self, iid: int, number: int, fix: dict, head_sha: str, note: str = "",
                                actions: list | None = None) -> None:
        inc = await self._to(iid, "APPLYING", f"{note}merging PR #{number}")
        if inc["approver"] == AUTO_APPROVER:
            try:  # the PR is the audit trail; say no human approved it
                await self.githost.comment(number, "Applied automatically by Devon in Trust mode, without human approval." + self._agreed(inc))
            except Exception as e:
                log.warning("#%d: could not comment on PR #%d: %s", iid, number, e)
        sha = await self.githost.merge_pr(number, f"{fix['title']} (#{number})", head_sha)
        self.store.update(iid, merge_sha=sha)
        ok, detail = await self.verifier.wait_synced(sha, self.s.sync_timeout_s)
        if not ok:
            raise Escalate(detail)
        if actions:
            await self._actions_after_merge(iid, actions)
        inc = await self._to(iid, "VERIFYING", f"ArgoCD synced {sha[:8]}; watching for {self.s.verify_window_s}s")
        ok, detail = await self.verifier.verify(inc, self.s.verify_window_s)
        if ok:
            inc = await self._to(iid, "RESOLVED", f"{detail}. Time to resolve: {int(time.time() - inc['created'])}s")
            self.store.update(iid, outcome="fixed")
            asyncio.create_task(self._postmortem(iid))
            return
        await self._to(iid, "ROLLED_BACK", detail)
        try:
            rsha = await self.repo.revert(sha, f"Revert \"{fix['title']}\"\n\nIncident #{iid}: fix did not resolve the problem: {detail}")
            note = f"reverted fix with commit {rsha[:8]}"
        except Exception as e:
            note = f"automatic revert FAILED ({e}); revert {sha[:8]} manually"
        raise Escalate(f"{note}. {detail}")

    @staticmethod
    def _agreed(inc: dict, text: str = " A blind second opinion agreed with the diagnosis.") -> str:
        return text if (inc.get("second_opinion") or {}).get("result") == "agreed" else ""

    def postmortem_markdown(self, iid: int) -> str:
        """Built from the incident record; no model call needed."""
        inc = self.store.get(iid)
        d, fix = inc.get("diagnosis") or {}, inc.get("fix") or {}
        tr = self.store.transitions(iid)
        timeline = "\n".join(f"- {utc(t['ts'])}  **{t['to_state']}**" + (f": {t['note']}" if t["note"] else "") for t in tr)
        sigs = self.store.signals(iid)
        detectors = ", ".join(sorted({s["source"] for s in sigs})) or "n/a"
        first = "; ".join(dict.fromkeys(s["summary"] for s in sigs[:3])) or inc["title"]
        evidence = "\n".join(f"- {e}" for e in d.get("evidence") or []) or "- n/a"
        took = int((inc["resolved"] or time.time()) - inc["created"])
        if inc.get("approver") == AUTO_APPROVER:
            approval = "applied automatically in Trust mode, without human approval" + self._agreed(inc, ", after a blind second opinion agreed")
        else:
            approval = f"approved by {inc.get('approver') or 'n/a'}"
            if inc.get("mode") == "trust" and inc.get("trust_reason"):
                approval += f" (Trust mode, not applied automatically: {inc['trust_reason']})"
        if inc.get("review"):
            approval += f". Extra review: {review.summary(inc['review'])}"
        merged = f", merged as `{inc['merge_sha'][:8]}`" if inc.get("merge_sha") else ""
        done = (inc.get("actions") or {}).get("results") or []
        actions = ("Cluster actions run by Devon (as devon-actor):\n" + "\n".join(
            f"- {utc(r['ts'])}  {describe(r)}: {r['outcome']}. {r.get('reason') or ''}" for r in done) + "\n\n") if done else ""
        return (f"# Postmortem: incident #{iid} ({inc['workload']})\n\n"
                f"## Summary\n{inc['workload']} in `{inc['namespace']}` was unhealthy for {took}s. "
                f"{d.get('root_cause', '')}\n\n"
                f"## Timeline (UTC)\n{timeline}\n\n"
                f"## Root cause\n{d.get('root_cause', 'n/a')}\n\n"
                f"Caused by commit `{d.get('suspect_commit') or 'n/a'}`: {d.get('suspect_change') or 'n/a'}{commit_warning(d)}\n\n"
                f"Evidence:\n{evidence}\n\n"
                f"## Fix\n{fix.get('title', 'n/a')} ({inc.get('pr_url') or 'no PR'}), {approval}{merged}. "
                f"{fix.get('summary', '')}\n\n{actions}"
                f"**Complexity** · {describe_assessment(fix)}\n\n"
                f"**Model confidence** · {describe_scores(d, fix)}\n\n"
                f"## Detection\nDetectors: {detectors}. First signals: {first}\n\n"
                f"## Prevention\n{self._prevention(inc, d)}")

    @staticmethod
    def _prevention(inc: dict, d: dict) -> str:
        if not inc.get("pr_url") and (inc.get("actions") or {}).get("results"):
            # Fixed by a cluster action: runtime state went bad, no commit was involved.
            return (f"- No change in git caused this: {inc['workload']} got into a bad runtime state. If it recurs, "
                    "look for the trigger (memory pressure, a dependency outage, a stuck connection) and consider a "
                    "readiness or liveness probe that would catch it.\n")
        return (f"- Review changes of class `{d.get('fix_class', 'n/a')}` carefully; this one passed review and broke {inc['workload']}.\n"
                "- Consider a policy or CI check that would have caught it before merge.\n")

    async def _postmortem(self, iid: int) -> None:
        inc = self.store.get(iid)
        try:
            md = self.postmortem_markdown(iid)
            day = datetime.fromtimestamp(inc["created"], timezone.utc).strftime("%Y-%m-%d")
            path = f"runbooks/postmortems/{day}-incident-{iid}-{inc['workload'].replace('/', '-')}.md"
            await self.repo.commit_main({path: md}, f"postmortem: incident #{iid} ({inc['workload']})")
            self.store.add_step(iid, "postmortem", path, md[:2000])
        except Exception as e:
            log.warning("postmortem for #%d failed: %s", iid, e)
