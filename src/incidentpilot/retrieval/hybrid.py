"""Hybrid retrieval over the runbook corpus: dense BGE and sparse BM25 prefetches fused with
reciprocal rank fusion in one `query_points` call."""

import logging
from collections.abc import Callable

from qdrant_client import QdrantClient, models

from incidentpilot.retrieval.sparse import query_vector

logger = logging.getLogger(__name__)

# ============= Constants =============

DENSE_VECTOR_NAME = "dense"
SPARSE_VECTOR_NAME = "sparse"
PREFETCH_LIMIT = 20
CHUNK_OVERSAMPLING = 4


def build_hybrid_request(dense_query: list[float], text: str, limit: int) -> dict:
    """
    Build the keyword arguments of a hybrid `query_points` call.

    Parameters
    ----------
    dense_query : list[float]
        Query embedding.
    text : str
        Query text for the sparse half.
    limit : int
        Number of fused points to return.

    Returns
    -------
    request_dict : dict
        `prefetch`, `query` and `limit`; the sparse prefetch is omitted when the query has
        no indexable term.
    """
    prefetch_list = [
        models.Prefetch(query=dense_query, using=DENSE_VECTOR_NAME, limit=PREFETCH_LIMIT)
    ]
    indices, values = query_vector(text)
    if indices:
        prefetch_list.append(
            models.Prefetch(
                query=models.SparseVector(indices=indices, values=values),
                using=SPARSE_VECTOR_NAME,
                limit=PREFETCH_LIMIT,
            )
        )
    return {
        "prefetch": prefetch_list,
        "query": models.FusionQuery(fusion=models.Fusion.RRF),
        "limit": limit,
    }


def rank_runbooks(points_list: list) -> list[dict]:
    """
    Collapse fused chunk hits into a runbook ranking, keeping each runbook's best chunk.

    Parameters
    ----------
    points_list : list
        Scored points with payloads `{runbook_id, chunk_id, title, content}`.

    Returns
    -------
    hits_list : list[dict]
        `{runbook_id, chunk_id, score, title, content}` in rank order, one per runbook.
    """
    hits_list: list[dict] = []
    seen_set: set[str] = set()
    for point in points_list:
        payload = point.payload or {}
        runbook_id = payload.get("runbook_id")
        if not runbook_id or runbook_id in seen_set:
            continue
        seen_set.add(runbook_id)
        hits_list.append(
            {
                "runbook_id": runbook_id,
                "chunk_id": payload.get("chunk_id"),
                "score": float(point.score),
                "title": payload.get("title", ""),
                "content": payload.get("content", ""),
            }
        )
    return hits_list


class HybridRetriever:
    """Runbook search."""

    def __init__(
        self,
        client: QdrantClient,
        runbook_collection: str,
        embed: Callable[[str], list[float]],
    ):
        """
        Bind the retriever to its collection.

        Parameters
        ----------
        client : QdrantClient
            Qdrant client.
        runbook_collection : str
            Runbook collection with named `dense` and `sparse` vectors.
        embed : Callable[[str], list[float]]
            Dense embedding function.
        """
        self.client = client
        self.runbook_collection = runbook_collection
        self.embed = embed

    def search_runbooks(self, text: str, k: int = 5) -> list[dict]:
        """
        Return the top `k` runbooks for a query.

        Parameters
        ----------
        text : str
            Query built from evidence and hypotheses.
        k : int
            Runbooks to return.

        Returns
        -------
        hits_list : list[dict]
            Ranked runbook hits.
        """
        response = self.client.query_points(
            collection_name=self.runbook_collection,
            with_payload=True,
            **build_hybrid_request(self.embed(text), text, k * CHUNK_OVERSAMPLING),
        )
        return rank_runbooks(response.points)[:k]
