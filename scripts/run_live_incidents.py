"""Inject planned incidents into the live sandbox, let the agent handle them, and record
each one for replay. Proposals are rejected, so nothing executes during recording."""

import argparse
import json

from dotenv import load_dotenv

from incidentpilot.eval.live_setup import build_harness, planned_incidents

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", default="compose", choices=["compose", "kubernetes"])
    parser.add_argument("--split", default=None, choices=["dev", "heldout"])
    parser.add_argument("--only", nargs="*", default=None, help="incident ids to run")
    parser.add_argument("--skip-recorded", action="store_true")
    args = parser.parse_args()

    profile = "kubernetes" if args.backend == "kubernetes" else "sandbox"
    harness = build_harness(o_record=True, profile=profile, backend=args.backend)
    recorder = harness.recorder
    if recorder is None:
        raise SystemExit("recording requires a recorder")
    planned_list = planned_incidents(args.backend, args.split)
    if args.only:
        planned_list = [item for item in planned_list if item["incident_id"] in args.only]

    for planned in planned_list:
        recording_dir = recorder.recordings_dir / planned["incident_id"]
        if args.skip_recorded and (recording_dir / "meta.json").exists():
            continue
        outcome = harness.run_incident(planned, o_approve=False)
        print(
            json.dumps(
                {
                    "incident_id": outcome["incident_id"],
                    "recording": outcome["recording"],
                    "agent_incidents": len(outcome["agent_incidents"]),
                }
            )
        )
