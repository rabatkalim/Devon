"""All runtime settings. Read from environment variables or .env."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    # LLM: any OpenAI-compatible endpoint (Groq now, Ollama on the closed network).
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""
    # Free-tier limits are per model, so the investigation and the blind second opinion use different models.
    model_fast: str = "qwen/qwen3.8-27b"     # explanations, blind second opinion
    model_smart: str = "openai/gpt-oss-20b"  # investigation and fixes
    llm_reasoning_effort: str = "low"  # gpt-oss only; low keeps hidden reasoning tokens (and rate-limit use) down
    llm_max_concurrency: int = 1  # free-tier rate limits are per minute; parallel calls just collide

    # Cluster access. Two identities, see infra/rbac/agent.yaml.
    # Admin kubectl context used only by setup scripts and the chaos harness, never by the agent.
    kube_context: str = "kind-devon"
    kubeconfig_read: Path = ROOT / ".work/devon-agent.kubeconfig"
    kubeconfig_gate: Path = ROOT / ".work/devon-gate.kubeconfig"
    # Deletes pods and Jobs for cluster actions (agent/actions.py), and nothing else.
    kubeconfig_actor: Path = ROOT / ".work/devon-actor.kubeconfig"
    # NoDecode: read "a,b" as a comma list instead of requiring JSON.
    watch_namespaces: Annotated[list[str], NoDecode] = ["demo"]
    # One Devon per namespace: its identities have a Role in the watched namespace only, so cluster-level
    # objects (nodes, PVs, storage classes) are not watched or offered to the model, and alerts about
    # them are left to someone else.
    namespace_scoped: bool = False
    # Name shown in every message, PR and page, e.g. "devon/shop". Empty = "devon/<first watched namespace>".
    devon_name: str = ""
    # Synthetic HTTP checks, "namespace/service:port/path=workload", comma separated. Only those in a
    # watched namespace run.
    probes: Annotated[list[str], NoDecode] = ["demo/frontend:80/=frontend", "demo/api:80/healthz=api",
                                               "demo/api:80/deps=api"]
    # Inside the cluster, identities without a kubeconfig file get one generated from these mounted
    # service-account tokens (the read identity uses the pod's own token).
    token_dir_read: Path = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    token_dir_gate: Path = Path("/var/run/secrets/devon/gate")
    token_dir_actor: Path = Path("/var/run/secrets/devon/actor")
    prometheus_url: str = "http://localhost:9090"
    alertmanager_url: str = "http://localhost:9093"
    argocd_namespace: str = "argocd"
    argocd_app: str = "demo"

    # GitOps repo.
    gitops_repo: str = "rabatkalim/devon-gitops"
    github_token: str = ""
    gitops_branch: str = "main"
    gitops_apps_path: str = "apps"
    gitops_workdir: Path = ROOT / ".work/agent-gitops"

    # Approvals.
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_approvers: Annotated[list[str], NoDecode] = []  # numeric user IDs and/or @usernames

    # Trust mode: "trust" lets Devon apply a qualifying fix without waiting for approval.
    # This is the mode at startup; the manager holds the live one.
    devon_mode: Literal["notrust", "trust"] = "notrust"
    trust_min_confidence: float = Field(0.85, ge=0, le=1)
    trust_max_auto_per_hour: int = Field(3, ge=0)
    # Before an automatic fix, a second model call diagnoses the same evidence without seeing the first
    # answer; if the two differ, a human decides (agent/second_opinion.py).
    trust_second_opinion: bool = True

    # Important incidents only (agent/review.py): a blind diagnostician and a skeptic check the answer before a
    # person sees it. About two more model calls; if they object, one more investigation and two more again.
    multi_agent: bool = False

    # Cluster actions (agent/actions.py): deleting a wedged pod, a failed Job or evicted pods as
    # devon-actor. Off until the devon-actor identity exists in the cluster.
    actions_enabled: bool = False
    max_actions_per_hour: int = Field(5, ge=0)  # incidents fixed by an action; then Devon escalates

    # Behaviour.
    agent_host: str = "0.0.0.0"
    agent_port: int = 8088
    # Address people use to open the scoreboard, for links in messages and PRs. Empty = http://<hostname>:<port>.
    public_url: str = ""
    # Shared secrets for the HTTP API. Empty = open (fine on a laptop; the agent warns at startup).
    # API_TOKEN: approve / reject / explain / clear on the scoreboard (the page asks for it once).
    # WEBHOOK_TOKEN: Alertmanager's bearer token for POST /alerts (run.sh puts it in Alertmanager's config).
    api_token: str = ""
    webhook_token: str = ""
    # Other Devons' scoreboard URLs for the fleet view (/fleet), comma separated. This Devon is always shown.
    fleet_peers: Annotated[list[str], NoDecode] = []
    db_path: Path = ROOT / ".work/devon.db"
    debounce_s: int = 30
    verify_window_s: int = 180
    sync_timeout_s: int = 240
    probe_interval_s: int = 15
    probe_failures_to_signal: int = 3
    log_poll_s: int = 15
    log_errors_to_signal: int = 3
    sweep_interval_s: int = 300
    max_tool_calls: int = 3  # follow-ups only; the evidence pack covers the usual fetches
    max_prs_per_hour: int = 5
    max_fix_attempts: int = 2
    min_confidence: float = Field(0.7, ge=0, le=1)
    # Simulation (agent/simulate.py): try the fix in a sandbox namespace before anyone sees it.
    # Needs the devon-sim identity and its guard policy (infra/rbac/sim.yaml).
    simulate: bool = False
    kubeconfig_sim: Path = ROOT / ".work/devon-sim.kubeconfig"
    sim_window_s: int = Field(90, ge=20)    # longest a sandbox run waits for both answers
    sim_healthy_s: int = Field(30, ge=5)    # the fix must stay healthy this long in the sandbox
    sim_max_age_s: int = Field(600, ge=60)  # sandboxes older than this are orphans and get deleted
    # Pre-merge check (agent/premerge.py): test developers' open pull requests in the same sandbox.
    premerge: bool = False
    premerge_poll_s: int = Field(15, ge=5)
    policies_dir: Path = ROOT / "infra/policies"
    bin_dir: Path = ROOT / ".work/bin"

    @field_validator("watch_namespaces", "telegram_approvers", "probes", "fleet_peers", mode="before")
    @classmethod
    def _split_csv(cls, v):
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, int):
            return [str(v)]
        return v

    @field_validator("watch_namespaces")
    @classmethod
    def _need_namespace(cls, v):
        if not v:
            raise ValueError("WATCH_NAMESPACES must name at least one namespace")
        return v

    @property
    def name(self) -> str:
        return self.devon_name or f"devon/{self.watch_namespaces[0]}"

    @property
    def gitops_url(self) -> str:
        return f"https://github.com/{self.gitops_repo}.git"


@lru_cache
def get_settings() -> Settings:
    return Settings()
