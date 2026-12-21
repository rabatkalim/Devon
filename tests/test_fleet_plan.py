"""DEVON_NAMESPACES -> one Devon per namespace (what ./run.sh --in-cluster installs)."""

import pytest
import yaml

from agent.config import ROOT
from agent.fleet_plan import alertmanager_values, parse_namespaces, plan

TEMPLATE = (ROOT / "infra/prometheus-values.yaml").read_text()


def test_namespaces_are_parsed_deduplicated_and_validated():
    assert parse_namespaces(" demo, shop ,demo,payments-api ") == ["demo", "shop", "payments-api"]
    for bad in ["", " , ", "Demo", "kube-system", "devon-system", "a_b", "x" * 50]:
        with pytest.raises(ValueError):
            parse_namespaces(bad)


def test_each_namespace_gets_its_own_release_path_bot_and_port():
    d = plan(["demo", "shop", "payments-api"], {"PROBES_PAYMENTS_API": "payments-api/pay:80/=pay",
                                                "GITOPS_PATH_SHOP": "teams/shop"})
    assert [x.release for x in d] == ["devon-demo", "devon-shop", "devon-payments-api"]
    assert [x.gitops_path for x in d] == ["apps", "teams/shop", "payments-api"]
    assert [x.port for x in d] == [8088, 8089, 8090]
    assert [x.telegram_var for x in d] == ["TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN_SHOP", "TELEGRAM_BOT_TOKEN_PAYMENTS_API"]
    assert d[0].probes == "" and d[1].probes.startswith("shop/storefront") and d[2].probes == "payments-api/pay:80/=pay"


def am(devons, token=""):
    return yaml.safe_load(alertmanager_values(TEMPLATE, "http://laptop:8088/alerts", devons, token))["alertmanager"]["config"]


def test_alerts_route_to_each_namespaces_devon_and_watchdog_to_all():
    cfg = am(plan(["demo", "shop", "pay"], {}), token="tok")
    rec = {r["name"]: r for r in cfg["receivers"]}
    assert rec["devon-agent"]["webhook_configs"][0]["url"] == "http://laptop:8088/alerts"
    assert rec["devon-pay"]["webhook_configs"][0]["url"] == "http://devon-pay.devon-system:8088/alerts"
    assert all(r["webhook_configs"][0]["http_config"]["authorization"]["credentials"] == "tok"
               for n, r in rec.items() if n != "null")
    routes = cfg["route"]["routes"]
    watchdog = [r for r in routes if r["matchers"] == ['alertname = "Watchdog"']]
    assert [r["receiver"] for r in watchdog] == ["devon-agent", "devon-shop", "devon-pay"]
    assert all(r.get("continue") for r in watchdog[:-1]) and not watchdog[-1].get("continue")
    ns_routes = {r["matchers"][0]: r["receiver"] for r in routes if r not in watchdog}
    assert ns_routes == {'namespace = "shop"': "devon-shop", 'namespace = "pay"': "devon-pay"}
    assert cfg["route"]["receiver"] == "devon-agent"  # demo and anything unrouted


def test_laptop_mode_sends_everything_to_the_one_agent_without_a_token():
    cfg = am(plan(["demo"], {}))
    assert [r["name"] for r in cfg["receivers"]] == ["null", "devon-agent"]
    assert "http_config" not in cfg["receivers"][1]["webhook_configs"][0]
    assert "&id" not in alertmanager_values(TEMPLATE, "http://x", plan(["demo", "shop"], {}), "t")
