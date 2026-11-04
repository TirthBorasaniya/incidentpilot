"""Run the end-to-end demo: inject a fault, show the diagnosis and approval card, approve,
and show the recovery and the postmortem. Needs the sandbox and the agent running."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.demo import run_demo
from incidentpilot.eval.live_setup import build_harness

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fault", default="F3", help="catalog fault to inject, F1 to F10")
    parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="approve through the admin endpoint instead of waiting for a click in Slack",
    )
    args = parser.parse_args()
    run_demo(build_harness(o_record=False), args.fault, args.auto_approve)
