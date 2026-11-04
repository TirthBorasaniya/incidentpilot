"""Render results/*.json into the marked blocks of README.md; with --check, only compare."""

import argparse
import sys
from pathlib import Path

from incidentpilot.common.results_render import render_readme
from incidentpilot.common.settings import REPO_ROOT, RESULTS_DIR

# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--readme", type=Path, default=REPO_ROOT / "README.md")
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    parser.add_argument("--check", action="store_true", help="fail if the README is out of date")
    args = parser.parse_args()

    current_text = args.readme.read_text()
    rendered_text = render_readme(current_text, args.results_dir)
    if rendered_text == current_text:
        print("README results blocks are up to date.")
        sys.exit(0)
    if args.check:
        print("README results blocks are out of date; run `make results`.")
        sys.exit(1)
    args.readme.write_text(rendered_text)
    print(f"Updated {args.readme}")
