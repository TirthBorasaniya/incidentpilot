"""Seeded incident plan: which incidents to inject, with which magnitudes, start delays and
distractors, and whether each belongs to the development or held-out split."""

import random
from typing import Any

from incidentpilot.common.config import load_config
from incidentpilot.eval.manifest import load_fault_catalog

# ============= Constants =============

SPLITS_LIST = ["dev", "heldout"]


# ============= Sampling =============


def sample_magnitude(magnitude_dict: dict, rng: random.Random) -> dict[str, Any]:
    """
    Draw one magnitude parameter from its catalog specification.

    Parameters
    ----------
    magnitude_dict : dict
        `{param, kind, min, max}` for ranges or `{param, kind, choices}` for choices.
    rng : random.Random
        Seeded generator.

    Returns
    -------
    params_dict : dict
        `{param_name: value}`.
    """
    kind = magnitude_dict["kind"]
    if kind == "int_range":
        value: Any = rng.randint(magnitude_dict["min"], magnitude_dict["max"])
    elif kind == "float_range":
        value = round(rng.uniform(magnitude_dict["min"], magnitude_dict["max"]), 3)
    elif kind == "choice":
        value = rng.choice(magnitude_dict["choices"])
    else:
        raise ValueError(f"unknown magnitude kind {kind}")
    return {magnitude_dict["param"]: value}


def sample_distractor(fault_id: str, catalog_dict: dict, rng: random.Random) -> dict:
    """
    Pick a distractor compatible with the fault.

    Parameters
    ----------
    fault_id : str
        Fault being injected.
    catalog_dict : dict
        Parsed fault catalog.
    rng : random.Random
        Seeded generator.

    Returns
    -------
    distractor_dict : dict
        `{kind, params, expected_alert}`.
    """
    distractors_dict = catalog_dict["distractors"]
    kind_list = [
        kind
        for kind, spec in distractors_dict.items()
        if fault_id not in spec.get("incompatible_faults", [])
    ]
    kind = rng.choice(sorted(kind_list))
    if kind == "low_severity_alert":
        return {"kind": kind, "params": {}, "expected_alert": distractors_dict[kind]["alert"]}
    service = rng.choice(distractors_dict[kind]["services"])
    return {
        "kind": kind,
        "params": {"service": service, "lines": rng.randint(5, 20)},
        "expected_alert": None,
    }


def distractor_indices(count: int, fraction: float, rng: random.Random) -> set[int]:
    """One-line helper choosing which of `count` incidents carry a distractor."""
    return set(rng.sample(range(count), round(count * fraction)))


# ============= Plan =============


def build_fault_plan(plan_dict: dict, catalog_dict: dict) -> list[dict]:
    """
    Build the plan for the Compose and Kubernetes backends.

    Parameters
    ----------
    plan_dict : dict
        Parsed `configs/eval/plan.yaml`.
    catalog_dict : dict
        Parsed `configs/eval/faults.yaml`.

    Returns
    -------
    planned_list : list[dict]
        One item per incident: `{incident_id, backend, split, fault_id, seed, params,
        start_delay_seconds, distractor}`.
    """
    planned_list = []
    delay_dict = plan_dict["start_delay_seconds"]

    for backend in ["compose", "kubernetes"]:
        backend_dict = plan_dict["backends"][backend]
        for fault_id in backend_dict["faults"]:
            for split in SPLITS_LIST:
                count = backend_dict[f"{split}_per_fault"]
                if count == 0:
                    continue
                incident_seed = hash_seed(plan_dict["seed"], backend, fault_id, split)
                rng = random.Random(incident_seed)
                for index in range(count):
                    planned_list.append(
                        {
                            "incident_id": f"{backend}-{split}-{fault_id}-{index:02d}",
                            "backend": backend,
                            "split": split,
                            "fault_id": fault_id,
                            "seed": incident_seed + index,
                            "params": sample_magnitude(
                                catalog_dict["faults"][fault_id]["magnitude"], rng
                            ),
                            "start_delay_seconds": rng.randint(
                                delay_dict["min"], delay_dict["max"]
                            ),
                            "distractor": None,
                        }
                    )
    assign_distractors(planned_list, plan_dict, catalog_dict)
    return planned_list


def assign_distractors(planned_list: list[dict], plan_dict: dict, catalog_dict: dict) -> None:
    """
    Give a distractor to `distractor_fraction` of the incidents of each backend and split,
    pooled across faults so the fraction holds for the split as a whole.

    Parameters
    ----------
    planned_list : list[dict]
        Planned incidents, modified in place.
    plan_dict : dict
        Parsed plan config.
    catalog_dict : dict
        Parsed fault catalog.
    """
    group_keys = sorted({(planned["backend"], planned["split"]) for planned in planned_list})
    for backend, split in group_keys:
        group_list = [
            planned
            for planned in planned_list
            if planned["backend"] == backend and planned["split"] == split
        ]
        rng = random.Random(hash_seed(plan_dict["seed"], backend, split, "distractors"))
        for index in sorted(
            distractor_indices(len(group_list), plan_dict["distractor_fraction"], rng)
        ):
            planned = group_list[index]
            planned["distractor"] = sample_distractor(planned["fault_id"], catalog_dict, rng)


def build_pushgateway_plan(plan_dict: dict) -> list[dict]:
    """
    Build the plan for the original Pushgateway harness used by the baseline.

    Parameters
    ----------
    plan_dict : dict
        Parsed `configs/eval/plan.yaml`.

    Returns
    -------
    planned_list : list[dict]
        One item per run: `{incident_id, backend, split, scenario, seed, params}`.
    """
    backend_dict = plan_dict["backends"]["pushgateway"]
    multiplier_dict = backend_dict["value_multiplier"]
    planned_list = []
    for scenario in backend_dict["scenarios"]:
        for split in SPLITS_LIST:
            incident_seed = hash_seed(plan_dict["seed"], "pushgateway", scenario, split)
            rng = random.Random(incident_seed)
            for index in range(backend_dict[f"{split}_per_scenario"]):
                planned_list.append(
                    {
                        "incident_id": f"pushgateway-{split}-{scenario}-{index:02d}",
                        "backend": "pushgateway",
                        "split": split,
                        "scenario": scenario,
                        "seed": incident_seed + index,
                        "params": {
                            "value_multiplier": round(
                                rng.uniform(multiplier_dict["min"], multiplier_dict["max"]), 3
                            )
                        },
                    }
                )
    return planned_list


def hash_seed(base_seed: int, *parts: str) -> int:
    """
    Derive a stable per-group seed; builtin hash() is salted per process, so it is unusable.

    Parameters
    ----------
    base_seed : int
        Seed from the plan config.
    *parts : str
        Group identifiers.

    Returns
    -------
    seed : int
        Deterministic 31-bit seed.
    """
    accumulator = base_seed
    for character in "/".join(parts):
        accumulator = (accumulator * 131 + ord(character)) % (2**31 - 1)
    return accumulator


def build_incident_plan(plan_path: str = "eval/plan.yaml") -> dict:
    """
    Build the full plan document written to `configs/eval/incident_plan.json`.

    Parameters
    ----------
    plan_path : str
        Plan config.

    Returns
    -------
    plan_document : dict
        `{version, seed, incidents: [...]}` with fault and Pushgateway incidents.
    """
    plan_dict = load_config(plan_path)
    catalog_dict = load_fault_catalog()
    return {
        "version": 1,
        "seed": plan_dict["seed"],
        "incidents": build_fault_plan(plan_dict, catalog_dict) + build_pushgateway_plan(plan_dict),
    }
