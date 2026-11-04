"""Renders results/*.json files into the marked blocks of the README, only where a file exists."""

import json
import re
from pathlib import Path
from typing import Any

# ============= Constants =============

BLOCK_PATTERN = re.compile(
    r"(?P<start><!-- results:(?P<name>[a-z0-9_]+):start -->\n)"
    r"(?P<body>.*?)"
    r"(?P<end><!-- results:(?P=name):end -->)",
    re.DOTALL,
)
START_MARKER_PATTERN = re.compile(r"<!-- results:[a-z0-9_]+:start -->")
MAX_LIST_ITEMS = 8
FLOAT_FORMAT = "{:.4g}"


# ============= Table rendering =============


def format_value(value: Any) -> str:
    """Format one scalar or short list of scalars for a table cell."""
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return FLOAT_FORMAT.format(value)
    if isinstance(value, list):
        return ", ".join(format_value(item) for item in value[:MAX_LIST_ITEMS])
    return str(value)


def flatten_metrics(metrics: dict, prefix: str = "") -> list[tuple[str, Any]]:
    """
    Flatten nested metric dicts into dotted keys, skipping lists of containers.

    Parameters
    ----------
    metrics : dict
        Metric values, possibly nested.
    prefix : str
        Dotted path of the enclosing dict.

    Returns
    -------
    rows_list : list[tuple[str, Any]]
        Pairs of dotted key and scalar or scalar-list value, in insertion order.
    """
    rows_list: list[tuple[str, Any]] = []
    for key, value in metrics.items():
        dotted_key = f"{prefix}{key}"
        if isinstance(value, dict):
            rows_list.extend(flatten_metrics(value, f"{dotted_key}."))
        elif isinstance(value, list) and any(isinstance(item, dict | list) for item in value):
            continue
        else:
            rows_list.append((dotted_key, value))
    return rows_list


def render_block(results: dict) -> str:
    """
    Render one results artifact as a provenance line and a metric table.

    Parameters
    ----------
    results : dict
        Parsed results file in the schema of CONVENTIONS section 7.

    Returns
    -------
    block : str
        Markdown with a trailing newline.
    """
    provenance = (
        f"Run `{results.get('run_id', 'unknown')}` at commit `{results.get('git_sha', 'unknown')}`"
        f" with config `{results.get('config_path', 'unknown')}`."
    )
    lines_list = [provenance, "", "| Metric | Value |", "|---|---|"]
    for key, value in flatten_metrics(results.get("metrics", {})):
        lines_list.append(f"| `{key}` | {format_value(value)} |")
    return "\n".join(lines_list) + "\n"


# ============= README rendering =============


def render_readme(readme_text: str, results_dir: Path) -> str:
    """
    Fill every marked block whose results file exists and leave the others untouched.

    Parameters
    ----------
    readme_text : str
        Current README content.
    results_dir : Path
        Directory holding `{name}.json` files.

    Returns
    -------
    rendered : str
        README content with the blocks of existing results files regenerated.

    Raises
    ------
    ValueError
        If a start marker has no matching end marker, or a results file is not valid JSON.
    """
    if len(START_MARKER_PATTERN.findall(readme_text)) != len(BLOCK_PATTERN.findall(readme_text)):
        raise ValueError("a results start marker has no matching end marker")

    def replace_block(match: re.Match) -> str:
        results_path = results_dir / f"{match.group('name')}.json"
        if not results_path.is_file():
            return match.group(0)
        try:
            results = json.loads(results_path.read_text())
        except json.JSONDecodeError as error:
            raise ValueError(f"{results_path} is not valid JSON: {error}") from error
        return f"{match.group('start')}\n{render_block(results)}\n{match.group('end')}"

    return BLOCK_PATTERN.sub(replace_block, readme_text)
