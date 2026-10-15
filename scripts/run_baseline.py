"""Run the baseline E1 on the original graph and the Pushgateway profile, live."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.baseline import run_baseline

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e1_baseline.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_baseline(args.config)}")
