"""Write the seeded incident plan, fixing the development and held-out split."""

import argparse
import json

from incidentpilot.common.settings import CONFIGS_DIR
from incidentpilot.eval.plan import build_incident_plan

# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="eval/plan.yaml")
    parser.add_argument("--output", default=str(CONFIGS_DIR / "eval" / "incident_plan.json"))
    args = parser.parse_args()

    plan_document = build_incident_plan(args.config)
    with open(args.output, "w") as plan_file:
        json.dump(plan_document, plan_file, indent=2)
        plan_file.write("\n")
    print(f"Wrote {len(plan_document['incidents'])} planned incidents to {args.output}")
