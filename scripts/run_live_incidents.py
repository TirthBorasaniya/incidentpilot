"""Record planned incidents without supervision. Checks what is needed, starts the sandbox and the
agent, injects one fault after another, saves each incident as it finishes, and stops everything.
Started again, it continues with the incidents that have no recording yet."""

import argparse
import os
import signal
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import FrameType

from dotenv import load_dotenv

from incidentpilot.common.config import load_config
from incidentpilot.common.models import node_model
from incidentpilot.common.results import git_sha
from incidentpilot.common.settings import REPO_ROOT, RESULTS_DIR
from incidentpilot.eval.live_setup import build_harness, build_recorder, planned_incidents
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.eval.recorded import recorded_row, write_recorded_results, write_run_files
from incidentpilot.eval.recording import UnattendedRecording, is_recorded, take_lock
from incidentpilot.eval.recording_checks import MISSING, run_checks
from incidentpilot.eval.recording_stack import (
    PROMETHEUS_CONTAINER,
    STAND_IN_SERVICE,
    RecordingStack,
    StackError,
    keep_awake,
    recording_environment,
)
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.replay.backend import load_recording

# ============= Constants =============

REHEARSAL_DIR = REPO_ROOT / ".tmp" / "rehearsal"
LOCK_PATH = REPO_ROOT / ".tmp" / "recording.lock"
PAGE_NAME = "inspector.html"
MINUTES_PER_INCIDENT = 11
# who rejects the proposals, as the incident records it, instead of a person's Slack id from .env
REJECTED_BY = "recording"


# ============= Output =============


class Log:
    """Prints progress lines and keeps them in a file, also after the terminal is closed."""

    def __init__(self, path: Path):
        """One-line helper binding the log to its file."""
        self.path = path

    def say(self, text: str) -> None:
        """One-line helper writing a line with the local time."""
        now = datetime.now().astimezone()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as log_file:
            log_file.write(f"{now:%Y-%m-%d %H:%M:%S %z} {text}\n")
        try:
            print(f"{now:%H:%M} {text}", flush=True)
        except OSError:
            # the terminal is gone, and the sandbox still has to be stopped
            return


def stop_on_signal(number: int, _: FrameType | None) -> None:
    """One-line helper turning a signal into an exit that still stops the sandbox."""
    raise SystemExit(f"stopped by signal {number}")


def write_outputs(recordings_dir: Path, results_dir: Path, incident_ids: list[str]) -> str:
    """
    Write the results file and the inspector's page from what is recorded so far.

    Parameters
    ----------
    recordings_dir : Path
        Root of the recordings.
    results_dir : Path
        Folder of the results file.
    incident_ids : list[str]
        Incidents in the order of the page.

    Returns
    -------
    text : str
        Where both are; empty when nothing is recorded.
    """
    run_paths = write_run_files(recordings_dir, incident_ids)
    if not run_paths:
        return ""
    recordings_list = [load_recording(path.parent) for path in run_paths]
    results_path = write_recorded_results(recordings_list, len(incident_ids), results_dir)
    page_path = recordings_dir / PAGE_NAME
    page_path.write_text(render_page([read_run(path) for path in run_paths]), encoding="utf-8")
    return f"{results_path.relative_to(REPO_ROOT)} and {page_path.relative_to(REPO_ROOT)}"


def saved_line(recording_dir: Path) -> str:
    """One-line helper summing up a saved incident."""
    row_dict = recorded_row(load_recording(recording_dir))
    return (
        f"  {'match' if row_dict['matches'] else 'no match'}: injected {row_dict['injected']}, "
        f"diagnosed {row_dict['diagnosed']}; {row_dict['model_requests']} requests, "
        f"{row_dict['tokens']:,} tokens"
    )


# ============= Recording =============


def groq_key() -> str:
    """One-line helper returning the key from the environment or .env, empty when there is none."""
    return os.environ.get("GROQ_API_KEY", "").strip()


def passes_checks(
    config_dict: dict, incidents_left: int, o_rehearsal: bool, say: Callable[[str], None]
) -> bool:
    """One-line helper reporting every check, and whether the recording can start."""
    say("checking what the recording needs")
    checks_list = run_checks(config_dict, groq_key(), incidents_left, o_rehearsal)
    for check in checks_list:
        say(f"  {check.level:8} {check.name:7} {check.text}")
    return all(check.level != MISSING for check in checks_list)


def record(
    planned_list: list[dict],
    config_dict: dict,
    recordings_dir: Path,
    o_rehearsal: bool,
    log: Log,
    save_outputs: Callable[[], str],
) -> None:
    """
    Start the sandbox and the agent, record the incidents that are left, and stop both.

    Parameters
    ----------
    planned_list : list[dict]
        Plan items; those with a recording are passed over.
    config_dict : dict
        Parsed `configs/eval/recording.yaml`.
    recordings_dir : Path
        Root of the recordings.
    o_rehearsal : bool
        Use the stand-in for the model.
    log : Log
        Receives the progress lines.
    save_outputs : Callable[[], str]
        Called after every saved incident.
    """
    os.environ.update(recording_environment(groq_key(), o_rehearsal))
    for number in (signal.SIGTERM, signal.SIGHUP):
        # a run under nohup is meant to outlive its terminal
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, stop_on_signal)
    harness = build_harness()
    harness.config.approver_user_id = REJECTED_BY
    stack = RecordingStack(
        harness,
        recordings_dir / "docker.log",
        o_rehearsal,
        config_dict["start_timeout_seconds"],
        log.say,
    )
    faults_dict = load_fault_catalog()["faults"]
    recording = UnattendedRecording(
        harness,
        build_recorder(PROMETHEUS_CONTAINER, recordings_dir),
        stack,
        config_dict,
        lambda planned: {
            "fault_name": faults_dict[planned["fault_id"]]["name"],
            "model": STAND_IN_SERVICE if o_rehearsal else node_model("diagnose"),
            "git_sha": git_sha(),
            "rehearsal": o_rehearsal,
        },
        log.say,
    )

    def after_each(planned: dict) -> None:
        log.say(f"{planned['incident_id']}: saved")
        try:
            log.say(saved_line(recordings_dir / planned["incident_id"]))
            save_outputs()
        # the recording is safe, and both files are written again at the end
        except Exception as error:  # noqa: BLE001
            log.say(f"the results are not written yet, {type(error).__name__}: {error}")

    with keep_awake():
        try:
            stack.start()
            for incident_id, problem in recording.run(planned_list, after_each).items():
                log.say(f"{incident_id} could not be recorded: {problem}")
        except StackError as error:
            log.say(f"the sandbox does not work, so the recording ends: {error}")
        except KeyboardInterrupt:
            log.say("interrupted")
        finally:
            stack.stop()


# ============= Main =============


def chosen_incidents(args: argparse.Namespace, config_dict: dict) -> list[dict]:
    """One-line helper returning the plan items to record: single ids, a split, or the ten of the
    config."""
    plan_dict = {item["incident_id"]: item for item in planned_incidents("compose", args.split)}
    ids_list = args.only or (list(plan_dict) if args.split else config_dict["incidents"])
    if unknown := sorted(set(ids_list) - set(plan_dict)):
        raise SystemExit(f"not in the incident plan: {', '.join(unknown)}")
    return [plan_dict[incident_id] for incident_id in ids_list]


def main() -> int:
    """
    Check, record what is left, and say where it is.

    Returns
    -------
    exit_code : int
        0 when every chosen incident is recorded, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="only check what is needed")
    parser.add_argument("--split", choices=["dev", "heldout"], help="record a whole split")
    parser.add_argument("--only", nargs="+", help="incident ids to record")
    parser.add_argument(
        "--rehearsal", action="store_true", help="use a stand-in for the model; needs no key"
    )
    args = parser.parse_args()
    load_dotenv()

    config_dict = load_config("eval/recording.yaml")
    planned_list = chosen_incidents(args, config_dict)
    root = REHEARSAL_DIR if args.rehearsal else REPO_ROOT
    recordings_dir = root / load_config("replay.yaml")["recordings_dir"]
    results_dir = REHEARSAL_DIR / "results" if args.rehearsal else RESULTS_DIR
    log = Log(recordings_dir / "recording.log")

    def missing_ids() -> list[str]:
        ids_list = [planned["incident_id"] for planned in planned_list]
        return [name for name in ids_list if not is_recorded(recordings_dir, name)]

    def save_outputs() -> str:
        return write_outputs(recordings_dir, results_dir, config_dict["incidents"])

    lock_file = take_lock(LOCK_PATH)
    if lock_file is None:
        print("another recording is running")
        return 1
    count = len(missing_ids())
    if count or args.check:
        # a check alone leaves no file behind
        say = print if args.check else log.say
        if not passes_checks(config_dict, count, args.rehearsal, say):
            say("something is missing, nothing was started")
            return 1
        if args.check:
            say("the recording can start")
            return 0
        log.say(f"incidents to record: {count}, about {count * MINUTES_PER_INCIDENT} minutes")
        record(planned_list, config_dict, recordings_dir, args.rehearsal, log, save_outputs)

    outputs = save_outputs()
    log.say(f"{len(planned_list) - len(missing_ids())} of {len(planned_list)} incidents recorded")
    if outputs:
        log.say(f"wrote {outputs}")
    if missing_ids():
        log.say("the same command continues with the rest")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
