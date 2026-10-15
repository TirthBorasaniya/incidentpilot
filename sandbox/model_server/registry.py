"""File-based model registry shared by every model-server replica and the retrain job.

Layout: `model_v{n}.onnx` files plus `registry.json` holding `{"active": n, "history":
[...], "versions": {n: {"source": ..., "created_at": ...}}}`. Writes take an exclusive
file lock so concurrent replicas and the retrain job never interleave updates.
"""

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

# ============= Constants =============

REGISTRY_FILE = "registry.json"
LOCK_FILE = ".registry.lock"


class RegistryError(RuntimeError):
    """The requested version does not exist or no previous version is available."""


class ModelRegistry:
    """Versioned model files with an active pointer and an activation history."""

    def __init__(self, root: str | Path):
        """
        Bind the registry to a directory.

        Parameters
        ----------
        root : str | Path
            Registry directory, created when absent.
        """
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    # ============= Locking and state =============

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold an exclusive lock on the registry for the duration of a block."""
        with (self.root / LOCK_FILE).open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _read_state(self) -> dict:
        """Return the registry state, empty when the file is absent."""
        path = self.root / REGISTRY_FILE
        if not path.exists():
            return {"active": None, "history": [], "versions": {}}
        return json.loads(path.read_text())

    def _write_state(self, state_dict: dict) -> None:
        """Atomically replace the registry state."""
        temp_path = self.root / f"{REGISTRY_FILE}.tmp"
        temp_path.write_text(json.dumps(state_dict, indent=2))
        os.replace(temp_path, self.root / REGISTRY_FILE)

    def state(self) -> dict:
        """Return a copy of the current registry state."""
        return self._read_state()

    def state_mtime(self) -> float:
        """Return the registry file modification time, 0 when absent."""
        path = self.root / REGISTRY_FILE
        return path.stat().st_mtime if path.exists() else 0.0

    # ============= Versions =============

    def model_path(self, version: int) -> Path:
        """One-line helper returning the file path of a version."""
        return self.root / f"model_v{version}.onnx"

    def register(self, model_bytes: bytes, source: str, o_activate: bool = False) -> int:
        """
        Store a new model version.

        Parameters
        ----------
        model_bytes : bytes
            Serialized ONNX model.
        source : str
            Producer, for example `initial`, `retrain-job`, `fault-injector`.
        o_activate : bool
            Make the new version active immediately.

        Returns
        -------
        version : int
            The new version number.
        """
        with self._locked():
            state_dict = self._read_state()
            existing_list = [int(key) for key in state_dict["versions"]]
            version = max(existing_list, default=0) + 1
            self.model_path(version).write_bytes(model_bytes)
            state_dict["versions"][str(version)] = {
                "source": source,
                "created_at": datetime.now(UTC).isoformat(),
            }
            if o_activate:
                state_dict["active"] = version
                state_dict["history"].append(version)
            self._write_state(state_dict)
        return version

    def activate(self, version_spec: int | str) -> int:
        """
        Make a version active. `previous` rolls back to the version active before this one.

        Parameters
        ----------
        version_spec : int | str
            A version number, or `previous`.

        Returns
        -------
        version : int
            The now-active version.

        Raises
        ------
        RegistryError
            If the version does not exist or there is no previous version.
        """
        with self._locked():
            state_dict = self._read_state()
            if version_spec == "previous":
                if len(state_dict["history"]) < 2:
                    raise RegistryError("no previous version to roll back to")
                state_dict["history"].pop()
                version = state_dict["history"][-1]
            else:
                version = int(version_spec)
                if str(version) not in state_dict["versions"]:
                    raise RegistryError(f"version {version} is not registered")
                state_dict["history"].append(version)
            state_dict["active"] = version
            self._write_state(state_dict)
        return version

    def active_version(self) -> int | None:
        """Return the active version number."""
        return self._read_state()["active"]

    def read_active(self) -> tuple[int, bytes]:
        """
        Return the active version and its bytes.

        Raises
        ------
        RegistryError
            If no version is active.
        """
        version = self.active_version()
        if version is None:
            raise RegistryError("no active model version")
        return version, self.model_path(version).read_bytes()
