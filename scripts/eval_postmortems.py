"""Run E5, postmortem quality, on replayed held-out incidents."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.postmortem_eval import run_postmortem_eval

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e5.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_postmortem_eval(args.config)}")
