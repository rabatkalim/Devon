"""One Devon per namespace, from a list: what ./run.sh --in-cluster installs for DEVON_NAMESPACES.

    uv run python -m agent.fleet_plan plan             # one line per Devon, tab separated, for run.sh
    uv run python -m agent.fleet_plan alertmanager ... # infra/prometheus-values.yaml with a route per Devon

Per namespace NS (settings come from the environment, i.e. .env as run.sh loads it):
  release      devon-NS in devon-system, scoreboard port-forwarded to 8088, 8089, ... in list order
  gitops path  apps for demo, NS otherwise; override with GITOPS_PATH_<NS>
  ArgoCD app   NS (run.sh creates it from infra/argocd/namespace-app.yaml unless NS is demo)
  probes       PROBES_<NS>; shop has defaults; otherwise none (watches, sweeps and alerts still run)
  Telegram     TELEGRAM_BOT_TOKEN for the first Devon, TELEGRAM_BOT_TOKEN_<NS> for the others
               (two Devons can't poll one bot); without one, approvals are on that Devon's scoreboard
  alerts       Alertmanager routes namespace="NS" to devon-NS; Watchdog goes to every Devon
<NS> is the namespace upper-cased with "-" as "_", e.g. PROBES_PAYMENTS_API.

Pure functions; run.sh does the cluster work. Tested in tests/test_fleet_plan.py.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parent.parent
NS_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$")
RESERVED = {"devon-system", "kube-system", "kube-public", "kube-node-lease", "argocd", "monitoring", "default"}
DEFAULT_PROBES = {
    "shop": "shop/storefront:80/=storefront,shop/cart:80/healthz=cart,shop/cart:80/deps=cart",
}
BASE_PORT = 8088


@dataclass
class DevonPlan:
    namespace: str
    release: str
    gitops_path: str
    argocd_app: str
    probes: str
    telegram_var: str
    port: int

    @property
    def service_url(self) -> str:
        return f"http://{self.release}.devon-system:8088"


def env_key(prefix: str, ns: str) -> str:
    return f"{prefix}_{ns.upper().replace('-', '_')}"


def parse_namespaces(value: str) -> list[str]:
    """'demo, shop' -> ['demo', 'shop']. Raises ValueError on anything that can't be a Devon's namespace."""
    out = []
    for ns in (x.strip() for x in (value or "").split(",")):
        if not ns:
            continue
        if not NS_RE.match(ns):
            raise ValueError(f"{ns!r} is not a valid namespace name (lowercase letters, digits, '-', at most 42 chars)")
        if ns in RESERVED:
            raise ValueError(f"{ns!r} is a system namespace; Devon watches application namespaces")
        if ns not in out:
            out.append(ns)
    if not out:
        raise ValueError("DEVON_NAMESPACES is empty")
    return out


def plan(namespaces: list[str], env: dict[str, str]) -> list[DevonPlan]:
    out = []
    for i, ns in enumerate(namespaces):
        out.append(DevonPlan(
            namespace=ns, release=f"devon-{ns}",
            gitops_path=env.get(env_key("GITOPS_PATH", ns)) or ("apps" if ns == "demo" else ns),
            argocd_app=ns,
            probes=env.get(env_key("PROBES", ns)) or DEFAULT_PROBES.get(ns, ""),
            telegram_var="TELEGRAM_BOT_TOKEN" if i == 0 else env_key("TELEGRAM_BOT_TOKEN", ns),
            port=BASE_PORT + i,
        ))
    return out


# Alerts about Devon itself go straight to the team's Telegram from Alertmanager: a Devon that is down
# can't report itself. HTML parse mode, Alertmanager's Go templates.
TELEGRAM_MESSAGE = (
    '{{ if eq .Status "firing" }}🚨 <b>{{ .CommonLabels.alertname }}</b>'
    '{{ else }}✅ <b>{{ .CommonLabels.alertname }} resolved</b>{{ end }}\n'
    '{{ range .Alerts }}{{ .Annotations.summary }}\n{{ .Annotations.description }}\n{{ end }}'
    '<i>from Prometheus, not from Devon</i>')


def alertmanager_values(template: str, default_webhook: str, devons: list[DevonPlan], token: str = "",
                        telegram_bot_token: str = "", telegram_chat_id: str = "") -> str:
    """The kube-prometheus-stack values with Alertmanager routing filled in.

    The first receiver (`devon-agent`) is the default: the laptop agent, or the first Devon in the cluster.
    Every other Devon gets namespace="NS" routed to its own webhook. Watchdog goes to all of them.
    Prometheus scrapes every Devon's /metrics (job "devon"), and alerts about Devon itself (Devon*) go
    to the team's Telegram chat directly when a bot token and chat id are given."""
    values = yaml.safe_load(template)
    first = urlparse(default_webhook)
    targets = [(first.netloc, devons[0].release if devons else "devon")]
    targets += [(f"{d.release}.devon-system:8088", d.release) for d in devons[1:]]
    spec = values.setdefault("prometheus", {}).setdefault("prometheusSpec", {})
    spec["additionalScrapeConfigs"] = [{
        "job_name": "devon", "metrics_path": "/metrics", "scrape_interval": "15s", "scrape_timeout": "5s",
        "static_configs": [{"targets": [t], "labels": {"devon": name}} for t, name in targets]}]
    am = values["alertmanager"]["config"]
    def http():  # a fresh dict each time, so the YAML has no anchors/aliases
        return {"http_config": {"authorization": {"credentials": token}}} if token else {}
    receivers = [{"name": "null"},
                 {"name": "devon-agent", "webhook_configs": [{"url": default_webhook, "send_resolved": True, **http()}]}]
    others = devons[1:]
    for d in others:
        receivers.append({"name": d.release,
                          "webhook_configs": [{"url": f"{d.service_url}/alerts", "send_resolved": True, **http()}]})
    names = ["devon-agent"] + [d.release for d in others]
    routes = [{"receiver": n, "matchers": ['alertname = "Watchdog"'], "repeat_interval": "2m",
               **({"continue": True} if i < len(names) - 1 else {})} for i, n in enumerate(names)]
    routes += [{"receiver": d.release, "matchers": [f'namespace = "{d.namespace}"']} for d in others]
    if telegram_bot_token and telegram_chat_id:
        receivers.append({"name": "team-telegram", "telegram_configs": [{
            "bot_token": telegram_bot_token, "chat_id": int(telegram_chat_id), "parse_mode": "HTML",
            "send_resolved": True, "message": TELEGRAM_MESSAGE}]})
        routes.insert(0, {"receiver": "team-telegram", "matchers": ['alertname =~ "Devon.*"'],
                          "group_by": ["alertname", "devon"], "group_wait": "0s", "repeat_interval": "1h"})
    am["route"]["receiver"] = "devon-agent"
    am["route"]["routes"] = routes
    am["receivers"] = receivers
    return yaml.safe_dump(values, sort_keys=False)


def main(argv: list[str]) -> None:
    env = dict(os.environ)
    try:
        devons = plan(parse_namespaces(env.get("DEVON_NAMESPACES", "demo,shop")), env)
    except ValueError as e:
        sys.exit(f"DEVON_NAMESPACES: {e}")
    if argv[:1] == ["plan"]:
        for d in devons:
            print("\t".join([d.namespace, d.release, d.gitops_path, d.argocd_app, d.probes or "-", d.telegram_var, str(d.port)]))
    elif argv[:1] == ["alertmanager"]:
        # alertmanager <template> <default webhook> <in-cluster: 0|1>
        template, webhook, in_cluster = argv[1], argv[2], argv[3] == "1"
        print(alertmanager_values(Path(template).read_text(), webhook, devons if in_cluster else devons[:1],
                                  env.get("WEBHOOK_TOKEN", ""), env.get("TELEGRAM_BOT_TOKEN", ""),
                                  env.get("TELEGRAM_CHAT_ID", "")))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
