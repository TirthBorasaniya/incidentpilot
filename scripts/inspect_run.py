"""Write recorded agent runs as one HTML page that shows where each statement comes from."""

import argparse
from dataclasses import replace
from pathlib import Path

from incidentpilot.inspector.incident import read_incident
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.inspector.run import Run

# ============= Constants =============

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_DIR = REPO_ROOT / "examples" / "runs"
RECORDINGS_DIR = REPO_ROOT / "recordings"
# the groups of the page with their runs, both in the order of the page; the incidents in the order
# in which they were recorded, because the log of one reaches into the next
EXAMPLES_DICT = {
    "Runs that went wrong": [
        "incidentpilot_retraining.json",
        "incidentpilot_feature_freshness.json",
        "tau_bench_retail_2.json",
        "tau2_bench_retail_47.json",
    ],
    "Ten incidents in the sandbox of this project. The agent's diagnosis matches the injected "
    "fault in 6, a table that knows only the alert's name in 8": [
        "compose-dev-F1-00.json",
        "compose-dev-F2-00.json",
        "compose-dev-F3-00.json",
        "compose-dev-F4-00.json",
        "compose-dev-F5-00.json",
        "compose-dev-F6-00.json",
        "compose-dev-F7-00.json",
        "compose-dev-F8-01.json",
        "compose-dev-F1-01.json",
        "compose-dev-F5-01.json",
    ],
}
KNOWN_IDS_SHOWN = 10


def read_stored_incident(incident_id: str, database: Path) -> Run:
    """
    Read an incident of the agent from its database.

    Parameters
    ----------
    incident_id : str
        Incident id.
    database : Path
        SQLite database of the agent.

    Returns
    -------
    run : Run
        The run.

    Raises
    ------
    SystemExit
        If the database or the incident does not exist.
    """
    # only this path needs the agent's dependencies
    from incidentpilot.common.audit import get_incident, list_incidents, read_model_calls

    if not database.is_file():
        raise SystemExit(f"{database} does not exist")
    incident = get_incident(incident_id, database)
    if incident is None:
        known = ", ".join(
            item["id"] for item in list_incidents(db_path=database)[-KNOWN_IDS_SHOWN:]
        )
        raise SystemExit(f"no incident {incident_id} in {database}; the latest are: {known}")
    return read_incident(incident, read_model_calls(incident_id, database))


def recorded_runs(recordings_dir: Path) -> list[Run]:
    """One-line helper reading the run files that `make record` wrote, in the order of their ids."""
    paths_list = sorted(recordings_dir.glob("*/run.json"))
    if not paths_list:
        raise SystemExit(f"no recorded incident in {recordings_dir}; `make record` makes them")
    return [read_run(path) for path in paths_list]


# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="*", type=Path, help="run files; the examples when empty")
    parser.add_argument("--incident", help="id of an incident of the agent instead of run files")
    parser.add_argument("--recorded", action="store_true", help="the incidents in recordings/")
    parser.add_argument(
        "--database", type=Path, default=REPO_ROOT / "data" / "agent" / "incidents.db"
    )
    parser.add_argument("--output", type=Path, default=REPO_ROOT / ".tmp" / "inspector.html")
    args = parser.parse_args()

    licenses = ""
    if args.incident:
        runs_list = [read_stored_incident(args.incident, args.database)]
    elif args.recorded:
        runs_list = recorded_runs(RECORDINGS_DIR)
    elif args.runs:
        runs_list = [read_run(path) for path in args.runs]
    else:
        runs_list = [
            replace(read_run(EXAMPLES_DIR / name), group=group)
            for group, names_list in EXAMPLES_DICT.items()
            for name in names_list
        ]
        licenses = (EXAMPLES_DIR / "LICENSES.md").read_text(encoding="utf-8")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_page(runs_list, licenses), encoding="utf-8")
    print(f"Wrote {len(runs_list)} runs to {args.output}")
