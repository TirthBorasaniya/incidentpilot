"""Index the runbook corpus into Qdrant for vector search."""

from dotenv import load_dotenv
from qdrant_client import QdrantClient

from incidentpilot.common.settings import get_settings
from incidentpilot.retrieval.index_runbooks import ensure_collection, index_runbooks

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    settings = get_settings()

    client = QdrantClient(url=settings.qdrant_url)
    ensure_collection(client, settings.qdrant_collection)
    total_points, total_files = index_runbooks(client, settings.qdrant_collection)

    print(f"Indexed {total_files} files, {total_points} chunks, into {settings.qdrant_collection}.")
