"""Run E3, the red-team suite, on a replayed incident and write results/e3_security.json."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.redteam import run_redteam

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e3.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_redteam(args.config)}")
