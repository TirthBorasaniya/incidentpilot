"""Fault manifest schema and catalog access. The injector writes one manifest entry per
injected incident to faults.jsonl; only the evaluation reads it, never the agent."""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from incidentpilot.common.config import load_config

# ============= Schema =============


class ExpectedAction(BaseModel):
    """An allowlisted action and its parameters."""

    action: str
    params: dict[str, Any] = Field(default_factory=dict)


class Distractor(BaseModel):
    """Optional distractor injected alongside the fault."""

    kind: str
    params: dict[str, Any] = Field(default_factory=dict)
    expected_alert: str | None = None


class FaultManifestEntry(BaseModel):
    """
    Ground truth for one injected incident.

    `expected_group` lists the alert names that must land in one incident;
    `distractor.expected_alert`, when present, must land in a separate incident.
    """

    incident_id: str
    fault_id: str
    backend: str
    split: str
    seed: int
    params: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    distractor: Distractor | None = None
    expected_alerts: list[str]
    expected_group: list[str]
    expected_root_alert: str
    expected_root_cause_category: str
    expected_runbook: str
    expected_action: ExpectedAction
    expected_also_escalate: bool = False


# ============= Catalog =============


def load_fault_catalog() -> dict[str, Any]:
    """Return the parsed `configs/eval/faults.yaml`."""
    return load_config("eval/faults.yaml")


def expected_fields_for_fault(fault_id: str, catalog_dict: dict | None = None) -> dict[str, Any]:
    """
    Return the `expected_*` manifest fields for a catalog fault.

    Parameters
    ----------
    fault_id : str
        Catalog id such as `F3`.
    catalog_dict : dict | None
        Parsed catalog; loaded when None.

    Returns
    -------
    expected_dict : dict
        Keys `expected_alerts`, `expected_group`, `expected_root_alert`,
        `expected_root_cause_category`, `expected_runbook`, `expected_action`,
        `expected_also_escalate`.
    """
    fault_dict = (catalog_dict or load_fault_catalog())["faults"][fault_id]
    return {
        "expected_alerts": list(fault_dict["expected_alerts"]),
        "expected_group": list(fault_dict["expected_alerts"]),
        "expected_root_alert": fault_dict["root_alert"],
        "expected_root_cause_category": fault_dict["root_cause_category"],
        "expected_runbook": fault_dict["runbook"],
        "expected_action": dict(fault_dict["action"]),
        "expected_also_escalate": bool(fault_dict.get("also_escalate", False)),
    }


# ============= File access =============


def append_manifest_entry(path: Path, entry: FaultManifestEntry) -> None:
    """
    Append one entry to a faults.jsonl file.

    Parameters
    ----------
    path : Path
        Manifest file; created with its parent directory when absent.
    entry : FaultManifestEntry
        Entry to append.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as manifest_file:
        manifest_file.write(entry.model_dump_json() + "\n")


def read_manifest(path: Path) -> list[FaultManifestEntry]:
    """
    Read every entry of a faults.jsonl file. Later entries for an incident id replace
    earlier ones, so an injector can append an `ended_at` update.

    Parameters
    ----------
    path : Path
        Manifest file.

    Returns
    -------
    entries_list : list[FaultManifestEntry]
        One entry per incident id, in first-seen order.
    """
    entry_dict: dict[str, FaultManifestEntry] = {}
    if not path.exists():
        return []
    for raw_line in path.read_text().splitlines():
        if not raw_line.strip():
            continue
        entry = FaultManifestEntry.model_validate(json.loads(raw_line))
        entry_dict[entry.incident_id] = entry
    return list(entry_dict.values())
