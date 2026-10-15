"""Index the runbook corpus into Qdrant with named dense (BGE) and sparse (BM25) vectors."""

import logging
import uuid

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    Modifier,
    PointStruct,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from incidentpilot.retrieval.hybrid import DENSE_VECTOR_NAME, SPARSE_VECTOR_NAME
from incidentpilot.retrieval.runbooks import Runbook, chunk_text, load_runbooks
from incidentpilot.retrieval.sparse import average_document_length, document_vector
from incidentpilot.tools.retrieval import embedding_model

logger = logging.getLogger(__name__)

# ============= Constants =============

VECTOR_SIZE = 384

# fixed namespace so point IDs are stable across runs and processes; builtin
# hash() is seeded per process, so it would insert duplicates on every re-index
POINT_ID_NAMESPACE = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")


def build_point_id(filename: str, chunk_index: int) -> str:
    """
    Derive a deterministic Qdrant point ID for one runbook chunk.

    Parameters
    ----------
    filename : str
        Runbook file the chunk came from.
    chunk_index : int
        Zero-based position of the chunk within that file.

    Returns
    -------
    point_id : str
        UUID5 string, identical for the same chunk on every run, so
        re-indexing overwrites in place instead of duplicating.
    """
    return str(uuid.uuid5(POINT_ID_NAMESPACE, f"{filename}_{chunk_index}"))


def ensure_collection(client: QdrantClient, collection_name: str) -> None:
    """
    Create the runbook collection with named dense and sparse vectors, recreating a
    collection from the earlier dense-only layout, which cannot hold sparse vectors.

    Parameters
    ----------
    client : QdrantClient
        Connected Qdrant client instance.
    collection_name : str
        Name of the collection to create.
    """
    if client.collection_exists(collection_name):
        info = client.get_collection(collection_name)
        vectors_config = info.config.params.vectors
        sparse_config = info.config.params.sparse_vectors or {}
        if (
            isinstance(vectors_config, dict)
            and DENSE_VECTOR_NAME in vectors_config
            and (SPARSE_VECTOR_NAME in sparse_config)
        ):
            return
        logger.warning("recreating %s with named dense and sparse vectors", collection_name)
        client.delete_collection(collection_name)

    client.create_collection(
        collection_name=collection_name,
        vectors_config={
            DENSE_VECTOR_NAME: VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
        },
        sparse_vectors_config={SPARSE_VECTOR_NAME: SparseVectorParams(modifier=Modifier.IDF)},
    )


def runbook_points(runbook: Runbook, average_length: float) -> list[PointStruct]:
    """
    Embed every chunk of one runbook into Qdrant points.

    Parameters
    ----------
    runbook : Runbook
        Parsed runbook.
    average_length : float
        Mean chunk token count over the corpus, for BM25 length normalization.

    Returns
    -------
    points_list : list[PointStruct]
        One point per chunk with payload `{runbook_id, title, content, filename, chunk_id}`.
    """
    chunks_list = chunk_text(runbook.body)
    embeddings_list = list(embedding_model().embed(chunks_list))
    points_list = []
    for chunk_index, chunk_value in enumerate(chunks_list):
        indices, values = document_vector(chunk_value, average_length)
        points_list.append(
            PointStruct(
                id=build_point_id(runbook.filename, chunk_index),
                vector={
                    DENSE_VECTOR_NAME: embeddings_list[chunk_index].tolist(),
                    SPARSE_VECTOR_NAME: SparseVector(indices=indices, values=values),
                },
                payload={
                    "runbook_id": runbook.runbook_id,
                    "title": runbook.title,
                    "content": chunk_value,
                    "filename": runbook.filename,
                    "chunk_id": f"{runbook.runbook_id}#{chunk_index}",
                },
            )
        )
    return points_list


def index_runbooks(client: QdrantClient, collection_name: str) -> dict:
    """
    Embed and upsert every runbook chunk into the Qdrant collection.

    Parameters
    ----------
    client : QdrantClient
        Connected Qdrant client instance.
    collection_name : str
        Name of the collection to upsert points into.

    Returns
    -------
    stats_dict : dict
        `{runbooks, chunks, chunks_per_runbook, average_chunk_tokens, collection_points}`.
    """
    runbook_dict = load_runbooks()
    all_chunks_list = [chunk for rb in runbook_dict.values() for chunk in chunk_text(rb.body)]
    average_length = average_document_length(all_chunks_list)
    chunks_per_runbook: dict[str, int] = {}

    for runbook in runbook_dict.values():
        points_list = runbook_points(runbook, average_length)
        client.upsert(collection_name=collection_name, points=points_list)
        chunks_per_runbook[runbook.runbook_id] = len(points_list)
        logger.info("indexed %s: %d chunks", runbook.filename, len(points_list))

    return {
        "runbooks": len(runbook_dict),
        "chunks": sum(chunks_per_runbook.values()),
        "chunks_per_runbook": chunks_per_runbook,
        "average_chunk_tokens": round(average_length, 2),
        "collection_points": client.count(collection_name, exact=True).count,
    }
