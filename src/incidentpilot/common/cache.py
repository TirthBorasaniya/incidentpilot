"""Content-addressed disk cache for LLM responses, keyed by the SHA-256 of the request."""

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ============= Keys =============


def canonical_json(value: Any) -> str:
    """One-line helper serializing a value deterministically for hashing."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def cache_key(model: str, messages: list[dict], params: dict) -> str:
    """
    Compute the cache key for one chat completion request.

    Parameters
    ----------
    model : str
        Model identifier.
    messages : list[dict]
        Chat messages in OpenAI format, each with `role` and `content`.
    params : dict
        Every other request parameter that influences the output (temperature,
        max_completion_tokens, response_format, tools, seed, reasoning_effort).

    Returns
    -------
    key : str
        64-character SHA-256 hex digest, stable across processes and Python versions.
    """
    payload = {"model": model, "messages": messages, "params": params}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ============= Cache =============


class DiskCache:
    """JSON files under `cache_dir/<first two hex chars>/<key>.json`."""

    def __init__(self, cache_dir: str | Path, o_run_from_scratch: bool = False):
        """
        Create the cache directory.

        Parameters
        ----------
        cache_dir : str | Path
            Root directory of the cache.
        o_run_from_scratch : bool
            Ignore existing entries on read, while still writing new ones.
        """
        self.cache_dir = Path(cache_dir)
        self.o_run_from_scratch = o_run_from_scratch
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        """One-line helper mapping a key to its file path."""
        return self.cache_dir / key[:2] / f"{key}.json"

    def get(self, key: str) -> dict | None:
        """
        Return the cached value for a key.

        Parameters
        ----------
        key : str
            Cache key.

        Returns
        -------
        value : dict | None
            Stored value, or None on a miss, a corrupt entry, or `o_run_from_scratch`.
        """
        if self.o_run_from_scratch:
            return None

        path = self._path(key)
        if not path.exists():
            return None

        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            logger.warning("corrupt cache entry %s, treating as a miss", path)
            return None

    def put(self, key: str, value: dict) -> None:
        """
        Store a value atomically, so a crash never leaves a partial entry.

        Parameters
        ----------
        key : str
            Cache key.
        value : dict
            JSON-serializable value.
        """
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        with os.fdopen(file_descriptor, "w") as temp_file:
            temp_file.write(canonical_json(value))
        os.replace(temp_path, path)
