#!/usr/bin/env bash
# Record `make demo` as a terminal recording and render it as a GIF. Needs asciinema, and agg
# for the GIF; the sandbox and the agent must already be running.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v asciinema >/dev/null || { echo "asciinema is required" >&2; exit 1; }
mkdir -p docs
asciinema rec --overwrite --command "make demo" docs/demo.cast
if command -v agg >/dev/null; then
  agg docs/demo.cast docs/demo.gif
else
  echo "agg is not installed; the recording is docs/demo.cast" >&2
fi
