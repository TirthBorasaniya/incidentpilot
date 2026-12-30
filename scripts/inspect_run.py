"""Write recorded agent runs as one HTML page that shows where each statement comes from."""

import argparse
from pathlib import Path

from incidentpilot.common.settings import REPO_ROOT
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run

# ============= Constants =============

EXAMPLES_DIR = REPO_ROOT / "examples" / "runs"
# the order on the page
EXAMPLES_LIST = [
    "incidentpilot_retraining.json",
    "incidentpilot_feature_freshness.json",
    "tau_bench_retail_2.json",
    "tau2_bench_retail_47.json",
]

# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="*", type=Path, help="run files; the examples when empty")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / ".tmp" / "inspector.html")
    args = parser.parse_args()

    paths_list = args.runs or [EXAMPLES_DIR / name for name in EXAMPLES_LIST]
    page = render_page([read_run(path) for path in paths_list])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(page, encoding="utf-8")
    print(f"Wrote {len(paths_list)} runs to {args.output}")
