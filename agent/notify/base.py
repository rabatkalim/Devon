"""Notifier interface. Telegram today; Mattermost / web page on the closed network.

Approvals flow back through `ApprovalHandler`, implemented by the incident manager.
"""

from __future__ import annotations

import html
import logging
from typing import Protocol

from agent import review
from agent.complexity import describe_assessment, describe_scores

log = logging.getLogger("devon.notify")

STATE_ICONS = {
    "DETECTED": "🔴", "TRIAGED": "🟠", "INVESTIGATING": "🔎", "FIX_PROPOSED": "🛠", "AWAITING_APPROVAL": "🙋",
    "APPLYING": "🚀", "VERIFYING": "⏱", "RESOLVED": "✅", "ROLLED_BACK": "↩️", "ESCALATED": "🧑‍🚒", "DROPPED": "⚪",
}


class ApprovalHandler(Protocol):
    async def approve(self, iid: int, who: str) -> str: ...
    async def reject(self, iid: int, who: str, reason: str) -> str: ...
    async def explain(self, iid: int) -> str: ...
    async def set_mode(self, mode: str, who: str) -> str: ...
    async def remember(self, text: str, who: str) -> str: ...
    async def forget(self, rule_id: str, who: str) -> str: ...
    def rules_text(self) -> str: ...


class Notifier(Protocol):
    async def start(self, handler: ApprovalHandler) -> None: ...
    async def stop(self) -> None: ...
    async def update(self, inc: dict, text: str) -> None: ...
    async def request_approval(self, inc: dict) -> None: ...
    async def announce(self, text: str) -> None: ...


def tag(name: str) -> str:
    """Which Devon is talking, e.g. "[devon/shop] ". Several Devons can share one chat."""
    return f"[{name}] " if name else ""


def approval_card(inc: dict, web_url: str = "", name: str = "") -> str:
    """HTML (Telegram subset) approval message."""
    d, fix, gate = inc.get("diagnosis") or {}, inc.get("fix") or {}, inc.get("gate") or {}
    e = html.escape
    lines = [
        f"🙋 {e(tag(name))}<b>Incident #{inc['id']}: {e(inc['workload'])}</b> needs approval",
        "",
        f"<b>Root cause:</b> {e(d.get('root_cause', '?'))}",
    ]
    if d.get("suspect_commit"):
        lines.append(f"<b>Caused by:</b> commit <code>{e(str(d['suspect_commit'])[:8])}</code>: {e(d.get('suspect_change') or '')}")
    if (check := d.get("commit_check") or {}).get("status") in ("failed", "unknown"):
        lines.append(f"⚠️ <b>Commit check {e(check['status'])}:</b> {e(check['detail'])}")
    if d.get("recalled"):
        lines.append("🧠 <b>Remembered:</b> " + ", ".join(f"#{int(i)}" for i in d["recalled"][:3])
                     + " (similar past incidents Devon used)")
    ev = d.get("evidence") or []
    if ev:
        lines += ["", "<b>Evidence:</b>"] + [f"• {e(str(x))[:200]}" for x in ev[:3]]
    lines += ["", f"<b>Fix:</b> {e(fix.get('title', ''))} (risk: {e(fix.get('risk', '?'))})"]
    if inc.get("pr_url"):
        lines.append(f"<b>PR:</b> {e(inc['pr_url'])}")
    checks = " ".join(f"{'✅' if c['ok'] else '❌'}{e(c['name'])}" for c in gate.get("checks", []))
    if checks:
        lines.append(f"<b>Checks:</b> {checks}")
    sim = next((c for c in gate.get("checks", []) if c.get("name") == "simulation"), None)
    if sim and sim.get("reason") != "disabled":
        lines.append(f"<b>Sandbox:</b> {e(sim.get('detail') or '')}")
    if gate.get("blast_radius"):
        lines.append(f"<b>Blast radius:</b> {e('; '.join(gate['blast_radius']))}")
    if inc.get("review"):
        lines.append(f"{'✅' if inc['review']['result'] == 'agreed' else '⚠️'} <b>Extra review:</b> {e(review.summary(inc['review']))}")
    lines.append(f"<b>Complexity</b> · {e(describe_assessment(fix))}")
    lines.append(f"<b>Model confidence</b> · {e(describe_scores(d, fix))}")
    if inc.get("trust_reason") and inc["trust_reason"] != (fix.get("assessment") or {}).get("reason"):
        lines.append(f"<b>Not applied automatically:</b> {e(inc['trust_reason'])}")
    if web_url:
        lines.append(f"<b>Details:</b> {e(web_url)}")
    return "\n".join(lines)


class ConsoleNotifier:
    """Logs updates; approvals happen on the scoreboard's web page (POST /api/incidents/{id}/approve)."""

    def __init__(self, name: str = ""):
        self.name = name

    async def start(self, handler: ApprovalHandler) -> None:
        log.info("console notifier active: approve incidents from the scoreboard page")

    async def stop(self) -> None:
        pass

    async def update(self, inc: dict, text: str) -> None:
        log.info("%s[#%s %s] %s", tag(self.name), inc["id"], inc["workload"], text)

    async def announce(self, text: str) -> None:
        log.info("%s", text)

    async def request_approval(self, inc: dict) -> None:
        log.info("%s[#%s] awaiting approval: %s (%s)", tag(self.name), inc["id"], (inc.get("fix") or {}).get("title"),
                 inc.get("pr_url"))
