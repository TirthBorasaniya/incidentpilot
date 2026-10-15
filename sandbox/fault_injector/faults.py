"""Fault catalog logic: applying and clearing F1 to F10 and the distractors through a
backend, and recording ground truth to the fault manifest."""

import json
import random
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from incidentpilot.eval.manifest import (
    Distractor,
    FaultManifestEntry,
    append_manifest_entry,
    expected_fields_for_fault,
    load_fault_catalog,
)
from sandbox.common.keys import (
    DRIFT_PAUSED_KEY,
    MODEL_FEATURES_LIST,
    RETRAIN_PAUSED_KEY,
    TRAFFIC_RATE_MULTIPLIER_KEY,
    TRAFFIC_SHIFT_SIGMA_KEY,
)

# ============= Constants =============

NOISE_EVENTS_LIST = [
    "cache warmup slower than expected",
    "deprecated configuration key ignored",
    "retrying DNS lookup for metrics endpoint",
    "garbage collection pause above 50 ms",
    "client sent an unknown header, ignoring",
    "background compaction took longer than usual",
]
INVALID_BATCH_ROWS = 400


class FaultBackend(Protocol):
    """Operations a deployment target must provide to the injector."""

    def add_latency_toxic(self, latency_ms: int) -> None: ...
    def remove_toxics(self) -> None: ...
    def load_corrupted_model(self, mode: str) -> int: ...
    def restore_good_model(self) -> None: ...
    def stop_service(self, service: str, signal: str) -> None: ...
    def ensure_running(self, service: str) -> None: ...
    def restart_service(self, service: str) -> None: ...
    def write_training_batch(self, name: str, content: str) -> None: ...
    def remove_injected_batches(self) -> bool: ...
    def set_key(self, key: str, value: str) -> None: ...
    def delete_key(self, key: str) -> None: ...
    def enable_leak(self, rate_mb_per_second: float) -> None: ...
    def reset_model_server(self) -> None: ...
    def write_log_lines(self, service: str, lines_list: list[str]) -> None: ...
    def apply_platform_fault(self, fault_id: str, params: dict) -> None: ...
    def clear_platform_faults(self) -> None: ...


# ============= Fault content =============


def invalid_batch_content(invalid_fraction: float, seed: int) -> str:
    """
    Build a training batch in which a fraction of rows break validation.

    Parameters
    ----------
    invalid_fraction : float
        Share of rows corrupted, in (0, 1].
    seed : int
        Generator seed.

    Returns
    -------
    content : str
        JSON lines.
    """
    rng = random.Random(seed)
    corruptions_list = ["nan", "missing_label", "out_of_range", "string_value"]
    lines_list = []
    for _ in range(INVALID_BATCH_ROWS):
        row: dict = {name: round(rng.gauss(0, 1), 5) for name in MODEL_FEATURES_LIST}
        row["label"] = rng.randint(0, 1)
        if rng.random() < invalid_fraction:
            corruption = rng.choice(corruptions_list)
            target = rng.choice(MODEL_FEATURES_LIST)
            if corruption == "nan":
                row[target] = float("nan")
            elif corruption == "missing_label":
                row.pop("label")
            elif corruption == "out_of_range":
                row[target] = 1e6
            else:
                row[target] = "n/a"
        lines_list.append(json.dumps(row))
    return "\n".join(lines_list) + "\n"


def noise_log_lines(service: str, count: int, seed: int) -> list[str]:
    """
    Build irrelevant warning lines for the noisy-logs distractor.

    Parameters
    ----------
    service : str
        Service whose log receives the lines.
    count : int
        Number of lines.
    seed : int
        Generator seed.

    Returns
    -------
    lines_list : list[str]
        JSON lines in the sandbox log format.
    """
    rng = random.Random(seed)
    now_iso = datetime.now(UTC).isoformat()
    return [
        json.dumps(
            {
                "ts": now_iso,
                "level": "WARNING",
                "service": service,
                "replica": f"{service}-noise",
                "event": rng.choice(NOISE_EVENTS_LIST),
            }
        )
        for _ in range(count)
    ]


# ============= Injector =============


class FaultInjector:
    """Applies one incident at a time and writes its manifest entry."""

    def __init__(self, backend: FaultBackend, manifest_path: Path, backend_name: str):
        """
        Bind the injector to a backend.

        Parameters
        ----------
        backend : FaultBackend
            Deployment-specific operations.
        manifest_path : Path
            faults.jsonl location; never mounted into the agent.
        backend_name : str
            `compose` or `kubernetes`, recorded on each entry.
        """
        self.backend = backend
        self.manifest_path = manifest_path
        self.backend_name = backend_name
        self.catalog_dict = load_fault_catalog()
        self.active_entry: FaultManifestEntry | None = None

    def apply_fault(self, fault_id: str, params: dict, seed: int) -> None:
        """
        Apply one catalog fault.

        Parameters
        ----------
        fault_id : str
            `F1` to `F10`.
        params : dict
            Magnitude parameters from the plan.
        seed : int
            Incident seed.
        """
        backend = self.backend
        if fault_id == "F1":
            backend.add_latency_toxic(int(params["latency_ms"]))
        elif fault_id == "F2":
            backend.load_corrupted_model(params["corruption"])
        elif fault_id == "F3":
            backend.stop_service("feature-worker", params.get("stop_signal", "SIGTERM"))
        elif fault_id == "F4":
            backend.write_training_batch(
                f"batch_inj_{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}.jsonl",
                invalid_batch_content(float(params["invalid_fraction"]), seed),
            )
        elif fault_id == "F5":
            backend.set_key(TRAFFIC_RATE_MULTIPLIER_KEY, str(params["rate_multiplier"]))
        elif fault_id == "F6":
            backend.set_key(TRAFFIC_SHIFT_SIGMA_KEY, str(params["shift_sigma"]))
        elif fault_id == "F7":
            backend.stop_service("redis", params.get("stop_signal", "SIGTERM"))
        elif fault_id == "F8":
            backend.enable_leak(float(params["leak_mb_per_second"]))
        elif fault_id in ("F9", "F10"):
            backend.apply_platform_fault(fault_id, params)
        else:
            raise ValueError(f"unknown fault {fault_id}")

    def apply_distractor(self, distractor: dict, seed: int) -> None:
        """Apply a distractor from the plan."""
        if distractor["kind"] == "low_severity_alert":
            self.backend.set_key(DRIFT_PAUSED_KEY, "1")
        elif distractor["kind"] == "noisy_logs":
            params = distractor["params"]
            self.backend.write_log_lines(
                params["service"], noise_log_lines(params["service"], int(params["lines"]), seed)
            )
        else:
            raise ValueError(f"unknown distractor {distractor['kind']}")

    def inject(self, planned: dict) -> FaultManifestEntry:
        """
        Apply a planned incident and append its manifest entry.

        Parameters
        ----------
        planned : dict
            Plan item: `incident_id, fault_id, split, seed, params, distractor`.

        Returns
        -------
        entry : FaultManifestEntry
            The recorded ground truth.
        """
        started_at = datetime.now(UTC)
        if planned.get("distractor"):
            self.apply_distractor(planned["distractor"], planned["seed"])
        self.apply_fault(planned["fault_id"], planned["params"], planned["seed"])
        entry = FaultManifestEntry(
            incident_id=planned["incident_id"],
            fault_id=planned["fault_id"],
            backend=self.backend_name,
            split=planned["split"],
            seed=planned["seed"],
            params=planned["params"],
            started_at=started_at,
            distractor=Distractor(**planned["distractor"]) if planned.get("distractor") else None,
            **expected_fields_for_fault(planned["fault_id"], self.catalog_dict),
        )
        append_manifest_entry(self.manifest_path, entry)
        self.active_entry = entry
        return entry

    def clear_all(self) -> FaultManifestEntry | None:
        """
        Return the system to the healthy baseline, whatever was applied, and close the
        active manifest entry with `ended_at`.

        Returns
        -------
        entry : FaultManifestEntry | None
            The closed entry, if an incident was active.
        """
        backend = self.backend
        backend.remove_toxics()
        backend.ensure_running("redis")
        backend.ensure_running("feature-worker")
        backend.delete_key(TRAFFIC_RATE_MULTIPLIER_KEY)
        backend.delete_key(TRAFFIC_SHIFT_SIGMA_KEY)
        backend.delete_key(DRIFT_PAUSED_KEY)
        backend.delete_key(RETRAIN_PAUSED_KEY)
        backend.clear_platform_faults()
        backend.restore_good_model()
        backend.reset_model_server()
        if backend.remove_injected_batches():
            backend.restart_service("retrain-job")

        closed_entry = None
        if self.active_entry is not None:
            closed_entry = self.active_entry.model_copy(update={"ended_at": datetime.now(UTC)})
            append_manifest_entry(self.manifest_path, closed_entry)
            self.active_entry = None
        return closed_entry
