"""Writer for results/*.json artifacts: run id, commit, config hash, environment and metrics."""

import json
import os
import platform
import subprocess
import sys
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from incidentpilot.common.config import file_sha256, repo_relative, resolve_config_path
from incidentpilot.common.settings import REPO_ROOT, RESULTS_DIR

# ============= Constants =============

SCHEMA_VERSION = 1
RECORDED_PACKAGES_LIST = [
    "langgraph",
    "langchain-core",
    "groq",
    "qdrant-client",
    "fastembed",
    "pydantic",
    "slack-bolt",
    "mcp",
    "kubernetes",
    "docker",
]


# ============= Environment capture =============


def git_sha() -> str:
    """Return the short HEAD commit hash, or `unknown` outside a git checkout."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return completed.stdout.strip()


def hardware_description() -> str:
    """Return a short description of the CPU architecture, core count, and memory."""
    memory_gb = None
    try:
        memory_gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
    except (ValueError, OSError, AttributeError):
        memory_gb = None
    memory_text = f", {memory_gb:.0f} GB" if memory_gb else ""
    return f"{platform.system()} {platform.machine()}, {os.cpu_count()} cores{memory_text}"


def environment_dict() -> dict[str, Any]:
    """Return the `environment` block: Python version, package versions, and hardware."""
    packages_dict = {}
    for package_name in RECORDED_PACKAGES_LIST:
        try:
            packages_dict[package_name] = metadata.version(package_name)
        except metadata.PackageNotFoundError:
            continue
    return {
        "python": platform.python_version(),
        "packages": packages_dict,
        "hardware": hardware_description(),
        "argv": sys.argv,
    }


# ============= Writer =============


def write_results(
    name: str,
    metrics: dict,
    config_path: str | Path,
    notes: str = "",
    results_dir: Path = RESULTS_DIR,
    extra: dict | None = None,
) -> Path:
    """
    Write one results artifact.

    Parameters
    ----------
    name : str
        File stem, for example `e1_incident_benchmark`.
    metrics : dict
        Metric values produced by the run.
    config_path : str | Path
        Config that drove the run; its SHA-256 is recorded.
    notes : str
        Free-text notes, for example caveats about the run.
    results_dir : Path
        Output directory.
    extra : dict | None
        Additional top-level keys, for example per-incident rows.

    Returns
    -------
    path : Path
        Path of the written file.
    """
    timestamp = datetime.now(UTC).replace(microsecond=0)
    resolved_config = resolve_config_path(config_path)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": f"{timestamp.strftime('%Y-%m-%dT%H-%M-%SZ')}_{name}",
        "git_sha": git_sha(),
        "timestamp_utc": timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_path": repo_relative(resolved_config),
        "config_sha256": file_sha256(resolved_config),
        "environment": environment_dict(),
        "metrics": metrics,
        "notes": notes,
    }
    if extra:
        payload.update(extra)

    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n")
    return path
