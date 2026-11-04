"""Tests for the results renderer: blocks fill only from existing files and stay invisible."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from incidentpilot.common.results_render import BLOCK_PATTERN, flatten_metrics, render_readme

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_README = "intro\n\n<!-- results:e9_demo:start -->\n<!-- results:e9_demo:end -->\n\noutro\n"
SAMPLE_RESULTS = {
    "run_id": "2026-01-01T00-00-00Z_e9_demo",
    "git_sha": "abc1234",
    "config_path": "configs/eval/demo.yaml",
    "metrics": {"accuracy": 0.5, "interval": [0.25, 0.75], "rows": [{"a": 1}], "n": {"total": 4}},
}


def test_no_results_files_leave_the_readme_unchanged(tmp_path):
    """Without a results file the block stays exactly as written."""
    assert render_readme(SAMPLE_README, tmp_path) == SAMPLE_README


def test_existing_results_fill_the_block_and_rendering_is_idempotent(tmp_path):
    """A results file fills its block with its metrics, and a second pass changes nothing."""
    (tmp_path / "e9_demo.json").write_text(json.dumps(SAMPLE_RESULTS))
    rendered = render_readme(SAMPLE_README, tmp_path)
    assert "| `accuracy` | 0.5 |" in rendered
    assert "| `interval` | 0.25, 0.75 |" in rendered
    assert "| `n.total` | 4 |" in rendered
    assert "`rows`" not in rendered
    assert rendered.startswith("intro") and rendered.endswith("outro\n")
    assert render_readme(rendered, tmp_path) == rendered


def test_blocks_without_a_file_are_untouched_when_others_are_filled(tmp_path):
    """Only blocks whose file exists are regenerated."""
    readme = SAMPLE_README + "<!-- results:e8_other:start -->\n<!-- results:e8_other:end -->\n"
    (tmp_path / "e9_demo.json").write_text(json.dumps(SAMPLE_RESULTS))
    rendered = render_readme(readme, tmp_path)
    assert rendered.endswith("<!-- results:e8_other:start -->\n<!-- results:e8_other:end -->\n")


def test_unbalanced_markers_and_invalid_json_are_errors(tmp_path):
    """A start marker without an end marker, or a corrupt results file, is not skipped."""
    with pytest.raises(ValueError, match="end marker"):
        render_readme("<!-- results:e9_demo:start -->\ntext\n", tmp_path)
    (tmp_path / "e9_demo.json").write_text("{not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        render_readme(SAMPLE_README, tmp_path)


def test_flatten_skips_lists_of_containers():
    """Nested dicts become dotted keys; lists of dicts are dropped."""
    rows = flatten_metrics({"a": {"b": 1}, "c": [{"x": 1}], "d": [1, 2]})
    assert rows == [("a.b", 1), ("d", [1, 2])]


def test_committed_readme_blocks_are_empty_and_invisible(tmp_path):
    """The committed README holds only empty marker pairs, so nothing renders until a run."""
    readme = (REPO_ROOT / "README.md").read_text()
    blocks_list = list(BLOCK_PATTERN.finditer(readme))
    assert blocks_list
    assert all(match.group("body") == "" for match in blocks_list)
    assert not re.search(r"^\| Metric \|", readme, re.MULTILINE)
    assert render_readme(readme, tmp_path) == readme


def test_check_passes_when_no_results_exist(tmp_path):
    """The script's --check mode succeeds against the committed README with no results."""
    completed = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "render_results.py"),
            "--check",
            "--results-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
