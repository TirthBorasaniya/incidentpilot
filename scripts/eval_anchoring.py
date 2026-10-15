"""Run E4, the anchoring comparison, on replayed held-out incidents."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.anchoring import run_anchoring

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e4.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_anchoring(args.config)}")
