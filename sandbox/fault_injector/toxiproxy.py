"""Toxiproxy HTTP calls shared by the Compose and Kubernetes fault backends."""

import httpx

# ============= Constants =============

TOXIC_NAME = "feature_store_latency"
PROXY_NAME = "redis"
HTTP_TIMEOUT_SECONDS = 10.0


def add_latency_toxic(base_url: str, latency_ms: int) -> None:
    """
    Add downstream latency on the Redis proxy.

    Parameters
    ----------
    base_url : str
        Toxiproxy API base URL.
    latency_ms : int
        Added latency; jitter is a tenth of it.
    """
    response = httpx.post(
        f"{base_url.rstrip('/')}/proxies/{PROXY_NAME}/toxics",
        json={
            "name": TOXIC_NAME,
            "type": "latency",
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": {"latency": latency_ms, "jitter": latency_ms // 10},
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def remove_toxics(base_url: str) -> None:
    """
    Remove every toxic from the Redis proxy.

    Parameters
    ----------
    base_url : str
        Toxiproxy API base URL.
    """
    root = f"{base_url.rstrip('/')}/proxies/{PROXY_NAME}/toxics"
    response = httpx.get(root, timeout=HTTP_TIMEOUT_SECONDS)
    response.raise_for_status()
    for toxic in response.json():
        httpx.delete(f"{root}/{toxic['name']}", timeout=HTTP_TIMEOUT_SECONDS).raise_for_status()
