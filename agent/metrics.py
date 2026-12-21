"""Devon's own metrics, in the Prometheus text format (GET /metrics). Devon watches the cluster;
Prometheus watches Devon: if this endpoint stops answering, or the detectors behind it stop
reporting, infra/monitoring/devon-rules.yaml fires DevonDown / DevonDetectorsStale and Alertmanager
tells the team directly (not through Devon, which may be the thing that's down).

No client library: a few gauges and counters computed from the incident store at scrape time.
"""

from __future__ import annotations

import time

STATES = ["DETECTED", "TRIAGED", "INVESTIGATING", "FIX_PROPOSED", "AWAITING_APPROVAL", "APPLYING", "VERIFYING",
          "RESOLVED", "ROLLED_BACK", "ESCALATED", "DROPPED"]
OPEN = set(STATES) - {"RESOLVED", "ESCALATED", "DROPPED"}
RESOLVE_BUCKETS = [60, 120, 180, 300, 600, 900, 1800, 3600]
# Seconds after which a detector that hasn't reported is not watching (the scoreboard's banner uses the same).
DETECTOR_LIMITS = {"watch": 120, "logs": 120, "probe": 120, "sweep": 400}


def _label(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class _Out:
    def __init__(self):
        self.lines: list[str] = []

    def metric(self, name: str, kind: str, help_: str, samples: list[tuple[dict, float]]) -> None:
        self.lines += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
        for labels, value in samples:
            lab = ",".join(f'{k}="{_label(v)}"' for k, v in labels.items())
            self.lines.append(f"{name}{{{lab}}} {value:g}" if lab else f"{name} {value:g}")

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def stale_detectors(last_run: dict[str, float], now: float) -> list[str]:
    """Detectors that haven't reported within their limit. One that never reported (still starting,
    or turned off) isn't counted: the scrape itself (up == 0) covers a Devon that never came up."""
    return sorted(k for k, lim in DETECTOR_LIMITS.items() if k in last_run and now - last_run[k] > lim)


def render(store, health, settings, mode: str, now: float | None = None) -> str:
    now = now or time.time()
    o = _Out()
    name = getattr(settings, "name", None) or f"devon/{settings.watch_namespaces[0]}"
    o.metric("devon_info", "gauge", "Devon instance (always 1)",
             [({"name": name, "namespaces": ",".join(settings.watch_namespaces), "model": settings.model_smart}, 1)])
    o.metric("devon_trust_mode", "gauge", "1 when Devon may merge low-risk fixes without a human (Trust mode)",
             [({}, 1 if mode == "trust" else 0)])

    # Is Devon watching? Ages of each detector's last report; the alert fires on the worst one.
    ages = {k: now - t for k, t in health.last_run.items()}
    o.metric("devon_detector_age_seconds", "gauge", "Seconds since each detector last reported",
             [({"detector": k}, round(v, 1)) for k, v in sorted(ages.items())])
    o.metric("devon_detectors_stale", "gauge", "Detectors silent for longer than their limit",
             [({}, len(stale_detectors(health.last_run, now)))])
    if health.last_watchdog:
        o.metric("devon_alertmanager_watchdog_age_seconds", "gauge",
                 "Seconds since Alertmanager's Watchdog heartbeat reached Devon", [({}, round(now - health.last_watchdog, 1))])

    # What Devon has done. Counters come from the store, so they survive restarts.
    rows = store._x("SELECT state, COUNT(*), COALESCE(SUM(tokens),0), COALESCE(SUM(llm_calls),0) "
                    "FROM incidents GROUP BY state").fetchall()
    by_state = {r[0]: r for r in rows}
    o.metric("devon_incidents", "gauge", "Incidents by current state",
             [({"state": s}, by_state[s][1] if s in by_state else 0) for s in STATES])
    o.metric("devon_incidents_open", "gauge", "Incidents Devon is working on or waiting for a human on",
             [({}, sum(r[1] for s, r in by_state.items() if s in OPEN))])
    o.metric("devon_incidents_total", "counter", "Incidents opened", [({}, sum(r[1] for r in rows))])
    o.metric("devon_llm_tokens_total", "counter", "LLM tokens used", [({}, sum(r[2] for r in rows))])
    o.metric("devon_llm_calls_total", "counter", "LLM calls made", [({}, sum(r[3] for r in rows))])
    auto = store._x("SELECT COUNT(*) FROM incidents WHERE approver = 'devon (trust)'").fetchone()[0]
    o.metric("devon_fixes_auto_applied_total", "counter", "Fixes applied in Trust mode without a human", [({}, auto)])

    # Time to resolve, as a histogram, so Grafana can show a median and the spread.
    durations = [r[0] for r in store._x("SELECT resolved - created FROM incidents "
                                        "WHERE state = 'RESOLVED' AND resolved IS NOT NULL").fetchall()]
    o.lines += ["# HELP devon_time_to_resolve_seconds Detection to verified fix, resolved incidents",
                "# TYPE devon_time_to_resolve_seconds histogram"]
    for b in RESOLVE_BUCKETS:
        o.lines.append(f'devon_time_to_resolve_seconds_bucket{{le="{b}"}} {sum(1 for d in durations if d <= b)}')
    o.lines += [f'devon_time_to_resolve_seconds_bucket{{le="+Inf"}} {len(durations)}',
                f"devon_time_to_resolve_seconds_sum {sum(durations):g}",
                f"devon_time_to_resolve_seconds_count {len(durations)}"]
    return o.text()
