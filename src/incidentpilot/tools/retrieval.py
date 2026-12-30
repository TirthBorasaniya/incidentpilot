"""The embedding model shared by indexing and retrieval."""

from functools import lru_cache

from fastembed import TextEmbedding

from incidentpilot.common.config import load_config

# ============= Constants =============

EMBEDDING_MODEL_NAME = load_config("retrieval.yaml")["embedding_model"]


@lru_cache(maxsize=1)
def embedding_model() -> TextEmbedding:
    """Load the BGE embedding model once per process."""
    return TextEmbedding(EMBEDDING_MODEL_NAME, threads=1)


def embed_query(text: str) -> list[float]:
    """One-line helper embedding a single query string."""
    return list(embedding_model().embed([text]))[0].tolist()
