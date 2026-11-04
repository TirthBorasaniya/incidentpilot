"""Run the incident benchmark on replayed recordings for every compared model."""

import argparse

from dotenv import load_dotenv

from incidentpilot.eval.benchmark import run_benchmark

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/e1.yaml")
    args = parser.parse_args()
    print(f"Wrote {run_benchmark(args.config)}")
