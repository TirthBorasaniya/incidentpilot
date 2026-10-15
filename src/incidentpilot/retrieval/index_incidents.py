"""Incident memory: one Qdrant point per closed incident holding its alerts, evidence
summary, diagnosis, action and outcome, searched as past incidents during retrieval."""

import uuid
from collections.abc import Callable

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from incidentpilot.retrieval.hybrid import DENSE_VECTOR_NAME
from incidentpilot.retrieval.index_runbooks import VECTOR_SIZE

# ============= Constants =============

MEMORY_NAMESPACE = uuid.UUID("2b1d6a1e-5f8e-4c1d-9b0a-7d3e2f1c4a5b")


def ensure_memory_collection(client: QdrantClient, collection_name: str) -> None:
    """Create the memory collection with a named dense vector when absent."""
    if client.collection_exists(collection_name):
        return
    client.create_collection(
        collection_name=collection_name,
        vectors_config={
            DENSE_VECTOR_NAME: VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
        },
    )


def memory_text(memory_dict: dict) -> str:
    """
    Render the text embedded for one incident.

    Parameters
    ----------
    memory_dict : dict
        `{alerts, evidence_summary, diagnosis_summary, root_cause_category, action, outcome}`.

    Returns
    -------
    text : str
        Text combining every field.
    """
    return (
        f"Alerts: {', '.join(memory_dict.get('alerts') or [])}. "
        f"Evidence: {memory_dict.get('evidence_summary') or ''} "
        f"Diagnosis ({memory_dict.get('root_cause_category')}): "
        f"{memory_dict.get('diagnosis_summary') or ''} "
        f"Action: {memory_dict.get('action')}. Outcome: {memory_dict.get('outcome')}."
    )


def write_incident_memory(
    client: QdrantClient,
    collection_name: str,
    incident_id: str,
    memory_dict: dict,
    embed: Callable[[str], list[float]],
) -> str:
    """
    Upsert one incident into memory; the point id is derived from the incident id.

    Parameters
    ----------
    client : QdrantClient
        Qdrant client.
    collection_name : str
        Memory collection.
    incident_id : str
        Incident id.
    memory_dict : dict
        Fields for `memory_text`.
    embed : Callable[[str], list[float]]
        Dense embedding function.

    Returns
    -------
    point_id : str
        UUID5 point id.
    """
    ensure_memory_collection(client, collection_name)
    point_id = str(uuid.uuid5(MEMORY_NAMESPACE, incident_id))
    text = memory_text(memory_dict)
    client.upsert(
        collection_name=collection_name,
        points=[
            PointStruct(
                id=point_id,
                vector={DENSE_VECTOR_NAME: embed(text)},
                payload={
                    "incident_id": incident_id,
                    "summary": text,
                    "action": memory_dict.get("action"),
                    "outcome": memory_dict.get("outcome"),
                },
            )
        ],
    )
    return point_id
