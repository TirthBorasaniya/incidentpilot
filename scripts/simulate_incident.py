"""Seed synthetic ML pipeline metrics to Prometheus Pushgateway to trigger
Alertmanager alerts and exercise the IncidentPilot agent end-to-end."""

import argparse
import sys

from dotenv import load_dotenv

from incidentpilot.eval.pushgateway_profile import SCENARIOS, clear_scenarios, run_scenario

# ============= Main =============

if __name__ == "__main__":
    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=list(SCENARIOS.keys()), default=None)
    parser.add_argument("--pushgateway-url", default="http://localhost:9091")
    parser.add_argument("--log-dir", default="./logs")
    parser.add_argument("--value-multiplier", type=float, default=1.0)
    parser.add_argument("--clear", action="store_true", help="delete every scenario metric")
    args = parser.parse_args()

    if args.clear:
        clear_scenarios(args.pushgateway_url)
        print("Cleared all scenario metrics from Pushgateway.")
        sys.exit(0)

    if args.scenario is None:
        print("Available scenarios:")
        for name in SCENARIOS:
            print(f"  {name}")
        sys.exit(0)

    pushed_value = run_scenario(
        args.scenario, args.pushgateway_url, args.log_dir, args.value_multiplier
    )
    print(
        f"Pushed {SCENARIOS[args.scenario]['metric']}={pushed_value} to Pushgateway. "
        "Alertmanager will fire in about 60 s. Watch Slack for the diagnosis."
    )
