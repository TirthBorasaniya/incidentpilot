"""Run E2, remediation and recovery, against the live sandbox."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.recovery import run_recovery

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e2.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_recovery(args.config)}")
