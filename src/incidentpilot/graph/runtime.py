"""Construction of live graph dependencies from settings."""

from qdrant_client import QdrantClient

from incidentpilot.common.cache import DiskCache
from incidentpilot.common.llm_client import LLMClient
from incidentpilot.common.settings import Settings, secret_value
from incidentpilot.graph.deps import GraphDeps
from incidentpilot.retrieval.hybrid import HybridRetriever
from incidentpilot.retrieval.index_incidents import write_incident_memory
from incidentpilot.retrieval.runbooks import load_runbooks
from incidentpilot.tools.context import ToolContext, default_tool_context
from incidentpilot.tools.retrieval import embed_query


def build_retriever(settings: Settings) -> HybridRetriever:
    """One-line helper building the hybrid retriever for the configured Qdrant."""
    return HybridRetriever(
        QdrantClient(url=settings.qdrant_url),
        settings.qdrant_collection,
        settings.qdrant_memory_collection,
        embed_query,
    )


def build_memory_writer(settings: Settings, collection_name: str | None = None):
    """
    Build the incident memory writer.

    Parameters
    ----------
    settings : Settings
        Runtime settings.
    collection_name : str | None
        Memory collection; the configured one when None.

    Returns
    -------
    writer : Callable[[str, dict], str]
        Writes one incident and returns its point id.
    """
    client = QdrantClient(url=settings.qdrant_url)
    collection = collection_name or settings.qdrant_memory_collection

    def writer(incident_id: str, memory_dict: dict) -> str:
        return write_incident_memory(client, collection, incident_id, memory_dict, embed_query)

    return writer


def build_live_deps(
    settings: Settings,
    llm_cache: DiskCache,
    tool_context: ToolContext | None = None,
    trace=None,
    notifier=None,
    executor=None,
) -> GraphDeps:
    """
    Dependencies for a live incident.

    Parameters
    ----------
    settings : Settings
        Runtime settings.
    llm_cache : DiskCache
        Shared LLM cache; each incident gets its own client so usage is per incident.
    tool_context : ToolContext | None
        Tool context; a live default when None.
    trace : Any
        Langfuse trace handle.
    notifier : Any
        Slack notifier.
    executor : Any
        Action executor client.

    Returns
    -------
    deps : GraphDeps
        Ready dependencies.
    """
    deps = GraphDeps(
        llm_client=LLMClient(
            secret_value(settings.groq_api_key), llm_cache, o_offline=settings.o_llm_offline
        ),
        retriever=build_retriever(settings),
        tool_context=tool_context or default_tool_context(),
        runbook_dict=load_runbooks(),
        notifier=notifier,
        executor=executor,
        memory_writer=build_memory_writer(settings),
        db_path=settings.db_path,
        approver_ids=settings.approver_id_set(),
        postmortem_dir=settings.postmortem_dir,
    )
    if trace is not None:
        deps.trace = trace
    return deps
