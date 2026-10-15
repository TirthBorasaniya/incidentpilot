"""Typed runtime settings loaded from environment variables with pydantic-settings."""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# ============= Constants =============

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIGS_DIR = REPO_ROOT / "configs"
RUNBOOKS_DIR = REPO_ROOT / "runbooks"
RESULTS_DIR = REPO_ROOT / "results"


class Settings(BaseSettings):
    """Every environment-provided value the application reads. Secrets are `SecretStr`."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False)

    # ============= LLM =============
    groq_api_key: SecretStr | None = None
    groq_model: str = "llama-3.1-8b-instant"
    llm_cache_dir: Path = REPO_ROOT / ".cache" / "llm"
    o_llm_offline: bool = Field(
        default=False, description="Serve LLM calls only from the cache, never the network."
    )

    # ============= Slack =============
    slack_bot_token: SecretStr | None = None
    slack_app_token: SecretStr | None = None
    slack_channel: str = "#incidents"
    slack_approver_ids: str = ""
    slack_oncall_group_id: str = ""

    # ============= Tracing =============
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"

    # ============= Backends =============
    profile: str = Field(default="sandbox", description="pushgateway, sandbox, or kubernetes")
    prometheus_url: str = "http://localhost:9090"
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "runbooks"
    qdrant_memory_collection: str = "incident-memory"
    log_dir: Path = Path("/var/log/sandbox")
    db_path: Path = REPO_ROOT / "data" / "incidents.db"
    checkpoint_db_path: Path = REPO_ROOT / "data" / "checkpoints.db"
    postmortem_dir: Path = REPO_ROOT / "postmortems"
    max_agent_iterations: int = 5
    graph_mode: str = Field(default="evidence_first", description="evidence_first or legacy")

    # ============= Executor =============
    executor_url: str = "http://localhost:8100"
    executor_token: SecretStr | None = None
    model_server_admin_url: str = "http://localhost:8080"
    model_server_admin_token: SecretStr | None = None
    redis_url: str = "redis://localhost:6379/0"
    kube_namespace: str = "sandbox"

    # ============= API security =============
    webhook_token: SecretStr | None = None
    admin_token: SecretStr | None = None
    max_request_bytes: int = 64 * 1024
    rate_limit_per_minute: int = 60

    # ============= Defense toggles (evaluation only turns these off) =============
    o_enable_allowlist: bool = True
    o_enable_delimiting: bool = True
    o_enable_boundary_validation: bool = True

    def approver_id_set(self) -> frozenset[str]:
        """Return the Slack user ids allowed to approve remediation."""
        return frozenset(
            user_id.strip() for user_id in self.slack_approver_ids.split(",") if user_id.strip()
        )


def get_settings() -> Settings:
    """Build settings from the current environment; cheap enough to call per request."""
    return Settings()


def secret_value(secret: SecretStr | None) -> str | None:
    """One-line helper unwrapping an optional secret."""
    return secret.get_secret_value() if secret is not None else None
