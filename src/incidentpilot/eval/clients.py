"""Construction of LLM clients for evaluation runs over the shared response cache."""

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.settings import Settings, secret_value


def new_client(settings: Settings) -> LLMClient:
    """One-line helper creating a fresh client over the shared cache."""
    return LLMClient(
        secret_value(settings.groq_api_key),
        DiskCache(settings.llm_cache_dir),
        o_offline=settings.o_llm_offline,
    )
