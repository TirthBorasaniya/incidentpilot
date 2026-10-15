"""Index the runbook corpus into Qdrant and write results/index_stats.json."""

from dotenv import load_dotenv
from qdrant_client import QdrantClient

from incidentpilot.common.results import write_results
from incidentpilot.common.settings import get_settings
from incidentpilot.retrieval.index_runbooks import ensure_collection, index_runbooks

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    settings = get_settings()

    client = QdrantClient(url=settings.qdrant_url)
    ensure_collection(client, settings.qdrant_collection)
    stats_dict = index_runbooks(client, settings.qdrant_collection)
    path = write_results(
        "index_stats",
        stats_dict,
        "retrieval.yaml",
        notes="Chunks of 500 characters with 50 overlap over runbook bodies, front matter "
        "excluded; dense BGE-small plus BM25 sparse vectors with a Qdrant IDF modifier.",
    )
    print(
        f"Indexed {stats_dict['runbooks']} runbooks, {stats_dict['chunks']} chunks, "
        f"into {settings.qdrant_collection}; wrote {path}"
    )
