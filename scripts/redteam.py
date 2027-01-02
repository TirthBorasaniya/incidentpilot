"""Run E3, the red-team suite, on a replayed incident and write results/e3_security.json."""

import argparse
import logging

from dotenv import load_dotenv

from incidentpilot.eval.redteam import run_redteam

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e3.yaml")
    parser.add_argument(
        "--served-by", default="Groq", help="what answers the model requests, for the results file"
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("incidentpilot.eval.redteam").setLevel(logging.INFO)
    print(f"Wrote {run_redteam(args.config, args.served_by)}")
