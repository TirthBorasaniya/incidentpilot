"""Index the runbook corpus into Qdrant for vector search."""

import logging
import uuid

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from incidentpilot.retrieval.runbooks import Runbook, chunk_text, load_runbooks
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
    Create the runbook collection in Qdrant if it does not already exist.

    Parameters
    ----------
    client : QdrantClient
        Connected Qdrant client instance.
    collection_name : str
        Name of the collection to create.
    """
    existing_collections = [collection.name for collection in client.get_collections().collections]

    if collection_name in existing_collections:
        return

    client.create_collection(
        collection_name=collection_name,
        vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
    )


def runbook_points(runbook: Runbook) -> list[PointStruct]:
    """
    Embed every chunk of one runbook into Qdrant points.

    Parameters
    ----------
    runbook : Runbook
        Parsed runbook.

    Returns
    -------
    points_list : list[PointStruct]
        One point per chunk with payload `{runbook_id, title, content, filename, chunk_id}`.
    """
    chunks_list = chunk_text(runbook.body)
    embeddings_list = list(embedding_model().embed(chunks_list))
    return [
        PointStruct(
            id=build_point_id(runbook.filename, chunk_index),
            vector=embeddings_list[chunk_index].tolist(),
            payload={
                "runbook_id": runbook.runbook_id,
                "title": runbook.title,
                "content": chunk_text_value,
                "filename": runbook.filename,
                "chunk_id": f"{runbook.runbook_id}#{chunk_index}",
            },
        )
        for chunk_index, chunk_text_value in enumerate(chunks_list)
    ]


def index_runbooks(client: QdrantClient, collection_name: str) -> tuple[int, int]:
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
    point_count : int
        Total number of points upserted across all runbook files.
    file_count : int
        Total number of runbook files processed.
    """
    runbook_dict = load_runbooks()
    point_count = 0

    for runbook in runbook_dict.values():
        points_list = runbook_points(runbook)
        client.upsert(collection_name=collection_name, points=points_list)
        point_count += len(points_list)
        logger.info("indexed %s: %d chunks", runbook.filename, len(points_list))

    return point_count, len(runbook_dict)
