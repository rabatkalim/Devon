"""HTTP: Alertmanager webhook, scoreboard + incident API, web approvals."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import httpx

import hmac

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel

from agent.complexity import confidence
from agent.detect import alert_signals
from agent.kube import token_hours_left
from agent import metrics as devon_metrics
from agent.store import TERMINAL

log = logging.getLogger("devon.server")
SCOREBOARD = Path(__file__).resolve().parent.parent / "scoreboard" / "index.html"
FLEET = SCOREBOARD.with_name("fleet.html")
OPEN_LIMIT = 10  # open incidents listed per Devon in the fleet view


class ModeChange(BaseModel):
    mode: str
    who: str = "web"


class Decision(BaseModel):
    who: str = "web"
    reason: str = ""


def presented_token(req: Request) -> str:
    auth = req.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return req.headers.get("x-devon-token", "").strip()


def token_guard(expected: str):
    """FastAPI dependency: 401 unless the request carries `expected` (no check when it is empty)."""
    def check(req: Request) -> None:
        if expected and not hmac.compare_digest(presented_token(req).encode(), expected.encode()):
            raise HTTPException(401, "missing or wrong token", headers={"WWW-Authenticate": "Bearer"})
    return check


def create_app(manager, store, health, settings, notifier_name: str) -> FastAPI:
    app = FastAPI(title="devon agent")
    # Changing things (approving a fix, clearing incidents) needs API_TOKEN; reading the board doesn't.
    write = [Depends(token_guard(getattr(settings, "api_token", "") or ""))]
    webhook = [Depends(token_guard(getattr(settings, "webhook_token", "") or ""))]

    @app.post("/alerts", dependencies=webhook)
    async def alerts(req: Request):
        payload = await req.json()
        sigs, watchdog = alert_signals(payload)
        if watchdog:
            health.last_watchdog = time.time()
        health.beat("alerts")
        # Only alerts about watched namespaces open incidents. Node alerts too, unless this Devon is
        # namespace-scoped: it can't see nodes, so another Devon (or a person) owns those.
        scoped = bool(getattr(settings, "namespace_scoped", False))
        sigs = [x for x in sigs if x.namespace in settings.watch_namespaces
                or (x.workload.startswith("node/") and not scoped)]
        for x in sigs:
            await manager.on_signal(x)
        return {"accepted": len(sigs)}

    def summary(inc: dict) -> dict:
        tr = store.transitions(inc["id"])
        d, fix = inc.get("diagnosis") or {}, inc.get("fix") or {}
        assessment = fix.get("assessment") or {}
        return {
            "id": inc["id"], "workload": inc["workload"], "namespace": inc["namespace"], "state": inc["state"],
            "severity": inc["severity"], "title": inc["title"], "created": inc["created"], "resolved": inc["resolved"],
            "duration": (inc["resolved"] or time.time()) - inc["created"], "pr_url": inc["pr_url"],
            "root_cause": d.get("root_cause"), "fix_title": (inc.get("fix") or {}).get("title"),
            "detectors": sorted({s["source"] for s in store.signals(inc["id"])}),
            "tokens": inc["tokens"], "llm_calls": inc.get("llm_calls") or 0, "approver": inc["approver"],
            "mode": inc["mode"], "trust_reason": inc["trust_reason"],
            "second_opinion": (inc.get("second_opinion") or {}).get("result"),
            "transitions": [{"to": t["to_state"], "ts": t["ts"], "note": t["note"]} for t in tr],
            # Enough of the diagnosis that the board can show the "why" without opening the incident.
            "suspect_commit": d.get("suspect_commit"), "suspect_change": d.get("suspect_change"),
            "confidence": confidence(d.get("confidence")), "fix_class": d.get("fix_class"),
            "fix_confidence": confidence(fix.get("confidence")),
            "complexity": assessment.get("level"), "complexity_reason": assessment.get("reason"),
            "trust_min_confidence": getattr(settings, "trust_min_confidence", 0.85),
            "escalate_reason": d.get("escalate_reason"), "evidence": (d.get("evidence") or [])[:3],
            "recalled": d.get("recalled") or [],
            "fix_risk": (inc.get("fix") or {}).get("risk"), "actions": inc.get("actions"),
            "last_step": next(({"kind": s["kind"], "name": s["name"], "ts": s["ts"]}
                               for s in reversed(store.steps(inc["id"]))), None),
        }

    @app.get("/api/incidents")
    async def incidents(limit: int = 50, cleared: bool = False):
        items = [summary(i) for i in store.list(limit, include_cleared=cleared)]
        done = [i for i in items if i["state"] in TERMINAL and i["state"] != "DROPPED"]
        fixed = [i for i in done if i["state"] == "RESOLVED"]
        return {
            "incidents": items,
            "stats": {
                "open": sum(1 for i in items if i["state"] not in TERMINAL),
                "resolved": len(fixed), "escalated": sum(1 for i in done if i["state"] == "ESCALATED"),
                "dropped": sum(1 for i in items if i["state"] == "DROPPED"),
                "mttr_s": (sum(i["duration"] for i in fixed) / len(fixed)) if fixed else None,
                "tokens": sum(i["tokens"] or 0 for i in items),
                "cleared": store.cleared_count(),
            },
        }

    # Declared before /api/incidents/{iid}/... so "clear" and "restore" are not read as ids.
    @app.post("/api/incidents/clear", dependencies=write)
    async def clear_all():
        n = store.clear_finished()
        return {"cleared": n, "message": f"cleared {n} finished incident{'s' if n != 1 else ''}"}

    @app.post("/api/incidents/restore", dependencies=write)
    async def restore_all():
        n = store.restore_cleared()
        return {"restored": n, "message": f"restored {n} incident{'s' if n != 1 else ''}"}

    @app.post("/api/incidents/{iid}/clear", dependencies=write)
    async def clear_one(iid: int):
        if not store.get(iid):
            raise HTTPException(404, "no such incident")
        if not store.clear_finished(iid):
            raise HTTPException(409, "only finished incidents can be cleared")
        return {"cleared": 1, "message": f"cleared incident #{iid}"}

    @app.get("/api/incidents/{iid}")
    async def incident(iid: int):
        inc = store.get(iid)
        if not inc:
            raise HTTPException(404, "no such incident")
        return {**summary(inc), "diagnosis": inc.get("diagnosis"), "fix": inc.get("fix"), "gate": inc.get("gate"),
                "triage": inc.get("triage"), "signals": store.signals(iid)[-40:], "steps": store.steps(iid)}

    @app.post("/api/incidents/{iid}/approve", dependencies=write)
    async def approve(iid: int, d: Decision):
        return {"message": await manager.approve(iid, d.who or "web")}

    @app.post("/api/incidents/{iid}/reject", dependencies=write)
    async def reject(iid: int, d: Decision):
        return {"message": await manager.reject(iid, d.who or "web", d.reason)}

    @app.post("/api/incidents/{iid}/explain", dependencies=write)
    async def explain(iid: int):
        return {"message": await manager.explain(iid)}

    @app.get("/api/mode")
    async def get_mode():
        return {"mode": manager.mode}

    @app.post("/api/mode", dependencies=write)
    async def set_mode(m: ModeChange):
        if m.mode not in ("trust", "notrust"):
            raise HTTPException(400, "mode must be trust or notrust")
        message = await manager.set_mode(m.mode, m.who or "web")
        return {"mode": manager.mode, "message": message}

    @app.get("/metrics")
    async def prometheus_metrics():
        mode = getattr(manager, "mode", None) or getattr(settings, "devon_mode", "notrust")
        text = await asyncio.to_thread(devon_metrics.render, store, health, settings, mode)
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    @app.get("/healthz")
    async def liveness():
        """For the liveness probe: fails when a detector has gone silent, so Kubernetes restarts a Devon
        that is up but no longer watching (a hung watch stream, a stuck thread), not only one that crashed."""
        stale = devon_metrics.stale_detectors(health.last_run, time.time())
        if stale:
            return JSONResponse({"ok": False, "stale_detectors": stale}, status_code=503)
        return {"ok": True}

    @app.get("/api/health")
    async def healthz():
        now = time.time()
        return {
            "detectors": {k: round(now - v) for k, v in health.last_run.items()},
            "watchdog_age_s": round(now - health.last_watchdog) if health.last_watchdog else None,
            "llm": {"base_url": settings.llm_base_url, "fast": settings.model_fast, "smart": settings.model_smart},
            "notifier": notifier_name, "verify_window_s": settings.verify_window_s,
            "name": getattr(settings, "name", None) or f"devon/{settings.watch_namespaces[0]}",
            "namespaces": list(settings.watch_namespaces),
            "namespace_scoped": bool(getattr(settings, "namespace_scoped", False)),
            "mode": getattr(manager, "mode", None) or getattr(settings, "devon_mode", "notrust"),
            "actions_enabled": bool(getattr(settings, "actions_enabled", False)),
            "token_hours_left": {name: (round(h, 1) if (h := token_hours_left(path)) is not None else None)
                                 for name, path in (("devon-agent", getattr(settings, "kubeconfig_read", None)),
                                                    ("devon-gate", getattr(settings, "kubeconfig_gate", None))) if path},
            "auth": {"api": bool(getattr(settings, "api_token", "")), "webhook": bool(getattr(settings, "webhook_token", ""))},
        }

    def fleet_entry(url: str, health: dict, data: dict) -> dict:
        items = data.get("incidents") or []
        return {"url": url, "ok": True, "name": health.get("name"), "namespaces": health.get("namespaces") or [],
                "mode": health.get("mode"), "stats": data.get("stats") or {},
                "open": [{k: i.get(k) for k in ("id", "workload", "state", "severity", "title", "created", "root_cause")}
                         for i in items if i.get("state") not in TERMINAL][:OPEN_LIMIT]}

    async def peer(c: httpx.AsyncClient, url: str) -> dict:
        try:
            h, d = await asyncio.gather(c.get(f"{url}/api/health"), c.get(f"{url}/api/incidents", params={"limit": 50}))
            h.raise_for_status()
            d.raise_for_status()
            return fleet_entry(url, h.json(), d.json())
        except Exception as e:  # one Devon being down must not break the page
            return {"url": url, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    @app.get("/api/fleet")
    async def fleet():
        """Every Devon in FLEET_PEERS plus this one. Fetched here, not by the browser, so the page
        needs no CORS and the peers' in-cluster addresses don't have to be reachable from a laptop."""
        own = fleet_entry(getattr(settings, "public_url", "") or "", await healthz(), await incidents(limit=50))
        peers = [u.rstrip("/") for u in getattr(settings, "fleet_peers", []) or []]
        async with httpx.AsyncClient(timeout=3) as c:
            others = await asyncio.gather(*(peer(c, u) for u in peers))
        return {"devons": [own, *others]}

    @app.get("/fleet")
    async def fleet_page():
        return FileResponse(FLEET)

    @app.get("/")
    async def board():
        return FileResponse(SCOREBOARD)

    return app
