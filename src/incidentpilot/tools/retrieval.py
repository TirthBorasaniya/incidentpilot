"""Runbook retrieval: the shared embedding model and the legacy dense-search tool used by
the original graph."""

import logging
from functools import lru_cache

from fastembed import TextEmbedding
from langchain_core.tools import tool
from qdrant_client import QdrantClient

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import get_settings
from incidentpilot.retrieval.runbooks import derive_runbook_id
from incidentpilot.tools.context import current_tool_context
from incidentpilot.tools.validation import (
    MAX_QUERY_CHARS,
    ToolInputError,
    validate_text,
)

logger = logging.getLogger(__name__)

# ============= Constants =============

EMBEDDING_MODEL_NAME = load_config("retrieval.yaml")["embedding_model"]
LEGACY_TOP_K = 2


@lru_cache(maxsize=1)
def embedding_model() -> TextEmbedding:
    """Load the BGE embedding model once per process."""
    return TextEmbedding(EMBEDDING_MODEL_NAME, threads=1)


def embed_query(text: str) -> list[float]:
    """One-line helper embedding a single query string."""
    return list(embedding_model().embed([text]))[0].tolist()


def payload_runbook_id(payload: dict) -> str:
    """One-line helper reading the runbook id from a point payload."""
    return payload.get("runbook_id") or derive_runbook_id(payload.get("filename", "unknown"))


# ============= Legacy tool =============


@tool
def search_runbooks(query: str) -> str:
    """
    Search the runbook corpus for sections relevant to the query.

    Parameters
    ----------
    query : str
        Natural language description of the failure or symptom.

    Returns
    -------
    result : str
        Top-2 matching runbook sections concatenated with separators.
    """
    context = current_tool_context()
    settings = get_settings()

    try:
        query = validate_text(query, MAX_QUERY_CHARS, "query")
    except ToolInputError as error:
        context.record("search_runbooks", {"query": query}, {"rejected": str(error)})
        return f"Rejected search_runbooks call: {error}"

    try:
        client = QdrantClient(url=settings.qdrant_url)
        search_results = client.query_points(
            collection_name=settings.qdrant_collection,
            query=embed_query(query),
            using="dense",
            limit=LEGACY_TOP_K,
        ).points
    # the broad catch is deliberate: the Qdrant client and fastembed raise a
    # wide range of unrelated error types, and a tool that raises would break
    # the agent loop instead of letting it degrade and report the failure
    except Exception as error:  # noqa: BLE001
        logger.warning("search_runbooks failed: %s", error)
        context.record("search_runbooks", {"query": query}, {"error": str(error)})
        return f"Failed to search runbook corpus: {error}"

    # payload is optional on a scored point, so a point indexed without one
    # degrades to a labelled empty section instead of raising
    payload_list = [point.payload or {} for point in search_results]
    sections_list = [
        f"### {payload.get('title', 'Untitled')}\n{payload.get('content', '')}\n\n---\n"
        for payload in payload_list
    ]
    context.record(
        "search_runbooks",
        {"query": query},
        {"runbook_ids": [payload_runbook_id(payload) for payload in payload_list]},
    )
    return "".join(sections_list)
