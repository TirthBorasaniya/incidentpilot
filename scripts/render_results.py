"""Render results/*.json into the blocks of docs/evaluation.md; with --check, only compare."""

import argparse
import sys
from pathlib import Path

from incidentpilot.common.results_render import render_blocks
from incidentpilot.common.settings import REPO_ROOT, RESULTS_DIR

# ============= Main =============

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document", type=Path, default=REPO_ROOT / "docs" / "evaluation.md")
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    parser.add_argument("--check", action="store_true", help="fail if the document is out of date")
    args = parser.parse_args()

    current_text = args.document.read_text()
    rendered_text = render_blocks(current_text, args.results_dir)
    if rendered_text == current_text:
        print("Results blocks are up to date.")
        sys.exit(0)
    if args.check:
        print("Results blocks are out of date; run `make results`.")
        sys.exit(1)
    args.document.write_text(rendered_text)
    print(f"Updated {args.document}")
