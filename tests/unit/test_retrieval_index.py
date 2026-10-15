"""Indexing and hybrid search against Qdrant's in-memory local mode, with a deterministic
stand-in for the embedding model so no model download is needed."""

import hashlib

import numpy as np
import pytest
from qdrant_client import QdrantClient

from incidentpilot.retrieval import index_runbooks as index_module
from incidentpilot.retrieval.hybrid import HybridRetriever
from incidentpilot.retrieval.index_incidents import write_incident_memory

pytestmark = pytest.mark.unit


def fake_vector(text: str) -> np.ndarray:
    """Bag-of-words hashed into 384 dimensions, normalized."""
    vector = np.zeros(index_module.VECTOR_SIZE)
    for token in text.lower().split():
        vector[int(hashlib.md5(token.encode()).hexdigest(), 16) % index_module.VECTOR_SIZE] += 1
    norm = np.linalg.norm(vector)
    return vector / norm if norm else vector


class FakeEmbedding:
    def embed(self, texts):
        return [fake_vector(text) for text in texts]


@pytest.fixture
def indexed_client(monkeypatch):
    monkeypatch.setattr(index_module, "embedding_model", lambda: FakeEmbedding())
    client = QdrantClient(":memory:")
    index_module.ensure_collection(client, "runbooks")
    stats = index_module.index_runbooks(client, "runbooks")
    return client, stats


def test_index_stats_cover_the_corpus(indexed_client):
    client, stats = indexed_client

    assert stats["runbooks"] == 23
    assert (
        stats["chunks"] == sum(stats["chunks_per_runbook"].values()) == stats["collection_points"]
    )


def test_reindexing_is_idempotent(indexed_client):
    """Deterministic point ids mean a second run overwrites instead of duplicating."""
    client, stats = indexed_client

    assert index_module.index_runbooks(client, "runbooks")["collection_points"] == stats["chunks"]


def test_hybrid_search_finds_the_matching_runbook(indexed_client):
    client, _ = indexed_client
    retriever = HybridRetriever(
        client, "runbooks", "memory", lambda text: fake_vector(text).tolist()
    )

    hits = retriever.search_runbooks(
        "redis_up is 0, errors with reason feature_store_unavailable, feature refresh failed", k=3
    )

    assert hits[0]["runbook_id"] == "redis-down"
    assert len({hit["runbook_id"] for hit in hits}) == len(hits)


def test_old_dense_only_collection_is_recreated():
    client = QdrantClient(":memory:")
    from qdrant_client.models import Distance, VectorParams

    client.create_collection(
        "runbooks", vectors_config=VectorParams(size=384, distance=Distance.COSINE)
    )
    index_module.ensure_collection(client, "runbooks")

    assert "sparse" in (client.get_collection("runbooks").config.params.sparse_vectors or {})


def test_incident_memory_round_trip():
    client = QdrantClient(":memory:")
    embed = lambda text: fake_vector(text).tolist()  # noqa: E731
    retriever = HybridRetriever(client, "runbooks", "memory", embed)

    assert retriever.search_memory("anything") == []
    write_incident_memory(
        client,
        "memory",
        "inc-1",
        {"alerts": ["ServiceDown"], "action": "restart_service", "outcome": "resolved"},
        embed,
    )
    write_incident_memory(
        client,
        "memory",
        "inc-1",
        {"alerts": ["ServiceDown"], "action": "restart_service", "outcome": "resolved"},
        embed,
    )

    hits = retriever.search_memory("ServiceDown restart_service")
    assert [hit["incident_id"] for hit in hits] == ["inc-1"]
