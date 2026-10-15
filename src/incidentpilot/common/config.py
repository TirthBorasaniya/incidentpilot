"""Loader for versioned YAML configuration files under configs/."""

import hashlib
from pathlib import Path
from typing import Any

import yaml

from incidentpilot.common.settings import CONFIGS_DIR, REPO_ROOT

# ============= Constants =============

SUPPORTED_CONFIG_VERSIONS = frozenset({1})


class ConfigError(ValueError):
    """Raised when a configuration file is missing, malformed, or of an unknown version."""


# ============= Loading =============


def resolve_config_path(name_or_path: str | Path) -> Path:
    """
    Resolve a config name such as `allowlists.yaml` or `eval/e1.yaml` to an absolute path.

    Parameters
    ----------
    name_or_path : str | Path
        Bare name relative to configs/, a repo-relative path, or an absolute path.

    Returns
    -------
    path : Path
        Absolute path to the file.
    """
    candidate = Path(name_or_path)
    if candidate.is_absolute():
        return candidate
    if (REPO_ROOT / candidate).exists():
        return REPO_ROOT / candidate
    return CONFIGS_DIR / candidate


def load_config(name_or_path: str | Path) -> dict[str, Any]:
    """
    Load a YAML config and check its `version` field.

    Parameters
    ----------
    name_or_path : str | Path
        Config name or path, see `resolve_config_path`.

    Returns
    -------
    config_dict : dict
        Parsed YAML mapping.

    Raises
    ------
    ConfigError
        If the file is absent, is not a mapping, or has an unsupported version.
    """
    path = resolve_config_path(name_or_path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")

    with path.open() as config_file:
        config_dict = yaml.safe_load(config_file)

    if not isinstance(config_dict, dict):
        raise ConfigError(f"config file {path} must contain a mapping")
    if config_dict.get("version") not in SUPPORTED_CONFIG_VERSIONS:
        raise ConfigError(
            f"config file {path} has unsupported version {config_dict.get('version')}"
        )

    return config_dict


def file_sha256(path: str | Path) -> str:
    """One-line helper returning the SHA-256 hex digest of a file."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def repo_relative(path: str | Path) -> str:
    """One-line helper rendering a path relative to the repository root when possible."""
    resolved = Path(path).resolve()
    try:
        return str(resolved.relative_to(REPO_ROOT))
    except ValueError:
        return str(resolved)
