"""Wire everything together and run: detectors, incident manager, web server, notifier."""

from __future__ import annotations

import asyncio
import logging
import signal
import socket

import uvicorn

from agent.config import get_settings
from agent.gate.validate import Gate
from agent.githost.github import GitHubHost
from agent.gitrepo import GitRepo
from agent.ingest.detectors import DetectorHealth, ProbeTarget, Watcher, run_log_tail, run_prober, run_sweep
from agent.kube import Kube, ensure_kubeconfig, token_hours_left
from agent.llm.client import LLM
from agent.manager import IncidentManager
from agent.notify.base import ConsoleNotifier
from agent.server import create_app
from agent.store import Store
from agent.tools.readonly import build_tools
from agent.verify import Verifier

log = logging.getLogger("devon")



def _web_url(s) -> str:
    return s.public_url.rstrip("/") if s.public_url else f"http://{socket.gethostname()}:{s.agent_port}"


def probe_targets(s) -> list[ProbeTarget]:
    """Configured probes in a watched namespace. A malformed entry is logged and skipped."""
    out = []
    for spec in s.probes:
        try:
            t = ProbeTarget.parse(spec)
        except ValueError:
            log.warning("ignoring malformed probe %r (want namespace/service:port/path=workload)", spec)
            continue
        if t.namespace in s.watch_namespaces:
            out.append(t)
    return out


async def main() -> None:
    s = get_settings()
    missing = [n for n, v in (("LLM_API_KEY", s.llm_api_key), ("GITHUB_TOKEN", s.github_token)) if not v]
    if missing:
        log.warning("missing settings: %s. Detection works; investigations/PRs will fail until set (see .env.example).",
                    ", ".join(missing))

    ns = s.watch_namespaces[0]
    # Inside the cluster there are no .work/*.kubeconfig files: build them from the mounted tokens.
    s.kubeconfig_read = ensure_kubeconfig(s.kubeconfig_read, s.token_dir_read, ns)
    s.kubeconfig_gate = ensure_kubeconfig(s.kubeconfig_gate, s.token_dir_gate, ns)
    s.kubeconfig_actor = ensure_kubeconfig(s.kubeconfig_actor, s.token_dir_actor, ns)
    if not s.api_token:
        log.warning("API_TOKEN is empty: anyone who can reach port %d can approve fixes on the scoreboard. "
                    "Set API_TOKEN before exposing it beyond this machine.", s.agent_port)
    if s.telegram_bot_token and not s.telegram_approvers:
        log.warning("TELEGRAM_APPROVERS is empty: anyone in the chat can approve fixes.")
    store = Store(s.db_path)
    kube = Kube(s.kubeconfig_read, namespace_scoped=s.namespace_scoped)
    repo = GitRepo(s.gitops_url, s.gitops_workdir, s.gitops_branch, s.github_token)
    try:
        await repo.sync()
    except Exception as e:
        log.warning("could not sync gitops repo yet: %s", e)
    tools = build_tools(s.kubeconfig_read, repo, s.prometheus_url, s.gitops_apps_path, s.argocd_namespace,
                        s.argocd_app, ns, allowed_namespaces=s.watch_namespaces if s.namespace_scoped else None)
    llm = LLM(s.llm_base_url, s.llm_api_key, s.model_fast, s.model_smart, s.llm_reasoning_effort, s.llm_max_concurrency)
    simulator = None
    if s.simulate or s.premerge:
        from agent.simulate import Simulator
        simulator = Simulator(s.kubeconfig_sim, s.probes, s.sim_window_s, s.sim_healthy_s, max_age_s=s.sim_max_age_s)
    gate = Gate(s.kubeconfig_gate, s.watch_namespaces[0], s.policies_dir, s.bin_dir, s.gitops_apps_path,
                simulator if s.simulate else None)
    web_url = _web_url(s)
    if s.telegram_bot_token and s.telegram_chat_id:
        from agent.notify.telegram import TelegramNotifier
        notifier, notifier_name = TelegramNotifier(s.telegram_bot_token, s.telegram_chat_id, s.telegram_approvers, web_url,
                                                   name=s.name), "telegram"
    else:
        notifier, notifier_name = ConsoleNotifier(name=s.name), "web"
    verifier = Verifier(kube, store, s.watch_namespaces, s.argocd_namespace, s.argocd_app, s.alertmanager_url,
                        is_ancestor=repo.is_ancestor)
    githost = GitHubHost(s.gitops_repo, s.github_token, s.gitops_branch)
    manager = IncidentManager(s, store, llm, tools, repo, githost, gate, notifier, kube, verifier, web_url)
    manager.recover_after_restart()

    health = DetectorHealth()
    loop = asyncio.get_running_loop()
    await notifier.start(manager)
    await manager.close_stale_prs()
    for ident, path in (("devon-agent", s.kubeconfig_read), ("devon-gate", s.kubeconfig_gate)):
        left = token_hours_left(path)
        if left is not None and left <= 0:
            log.error("%s token in %s has EXPIRED: every cluster call will fail. Run `make kubeconfigs`.", ident, path)
        elif left is not None and left < 24:
            log.warning("%s token expires in %.0fh. Run `make kubeconfigs` before then.", ident, left)
    Watcher(kube, s.watch_namespaces, s.argocd_namespace, manager.emit, health, loop, s.argocd_app).start()
    targets = probe_targets(s)
    bg = [
        asyncio.create_task(run_sweep(kube, s.watch_namespaces, s.argocd_namespace, s.argocd_app, s.sweep_interval_s, manager.emit, health)),
        asyncio.create_task(run_log_tail(kube, s.watch_namespaces, s.log_poll_s, s.log_errors_to_signal, manager.emit, health)),
        asyncio.create_task(run_prober(kube, targets, s.probe_interval_s, s.probe_failures_to_signal, manager.emit, health)),
    ]
    if simulator:
        from agent.simulate import run_sim_sweep
        bg.append(asyncio.create_task(run_sim_sweep(simulator, s.sweep_interval_s)))

    if s.premerge:
        from agent.premerge import PreMerge, run_premerge
        bg.append(asyncio.create_task(run_premerge(PreMerge(s, store, repo, githost, simulator, notifier), s.premerge_poll_s)))

    app = create_app(manager, store, health, s, notifier_name)
    server = uvicorn.Server(uvicorn.Config(app, host=s.agent_host, port=s.agent_port, log_level="warning"))
    log.info("%s up: namespaces=%s%s  scoreboard http://localhost:%d  llm=%s (%s / %s)  approvals=%s",
             s.name, ",".join(s.watch_namespaces), " (namespace-scoped)" if s.namespace_scoped else "",
             s.agent_port, s.llm_base_url, s.model_fast, s.model_smart, notifier_name)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    srv = asyncio.create_task(server.serve())
    await stop.wait()
    server.should_exit = True
    for t in bg:
        t.cancel()
    await notifier.stop()
    await srv


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())


if __name__ == "__main__":
    run()
