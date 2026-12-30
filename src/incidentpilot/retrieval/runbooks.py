"""Runbook corpus loading: YAML front matter parsing, body chunking and the text for a prompt."""

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from incidentpilot.common.config import load_config
from incidentpilot.common.settings import RUNBOOKS_DIR

# ============= Constants =============

FRONT_MATTER_PATTERN = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
RETRIEVAL_CONFIG = load_config("retrieval.yaml")
CHUNK_SIZE_CHARS = int(RETRIEVAL_CONFIG["chunk_size_chars"])
CHUNK_OVERLAP_CHARS = int(RETRIEVAL_CONFIG["chunk_overlap_chars"])
CONTRAINDICATIONS_START = "## contraindication"
LEFT_OUT_NOTE = "[The rest of this section is left out.]"
NO_CONTRAINDICATIONS_NOTE = (
    "[This runbook has no Contraindications section. It does not say which actions would be wrong.]"
)


@dataclass
class Runbook:
    """One runbook. `allowed_actions` items are `{"action": str, "params": dict}`."""

    runbook_id: str
    title: str
    body: str
    filename: str
    alerts_list: list[str] = field(default_factory=list)
    root_cause_category: str | None = None
    allowed_actions_list: list[dict] = field(default_factory=list)
    verification_query: str | None = None


# ============= Parsing =============


def split_front_matter(content: str) -> tuple[dict, str]:
    """
    Separate YAML front matter from the markdown body.

    Parameters
    ----------
    content : str
        Full file content.

    Returns
    -------
    front_matter_dict : dict
        Parsed front matter, empty when absent.
    body : str
        Markdown after the front matter.
    """
    match = FRONT_MATTER_PATTERN.match(content)
    if match is None:
        return {}, content
    front_matter_dict = yaml.safe_load(match.group(1)) or {}
    return front_matter_dict, content[match.end() :]


def derive_runbook_id(filename: str) -> str:
    """One-line helper deriving `checkpoint-missing` from `12_checkpoint_missing.md`."""
    stem = Path(filename).stem
    return re.sub(r"^\d+_", "", stem).replace("_", "-")


def extract_title(body: str) -> str:
    """One-line helper extracting the first H1 line from runbook content."""
    title_lines = [line for line in body.splitlines() if line.startswith("# ")]
    return title_lines[0].lstrip("# ").strip() if title_lines else "Untitled"


def normalize_actions(raw_actions: list) -> list[dict]:
    """
    Normalize `allowed_actions` entries to `{"action": ..., "params": {...}}`.

    Parameters
    ----------
    raw_actions : list
        Entries that are either a bare action name or a mapping with `action` and `params`.

    Returns
    -------
    actions_list : list[dict]
        Normalized entries.
    """
    actions_list = []
    for entry in raw_actions or []:
        if isinstance(entry, str):
            actions_list.append({"action": entry, "params": {}})
        elif isinstance(entry, dict) and "action" in entry:
            actions_list.append(
                {"action": entry["action"], "params": dict(entry.get("params") or {})}
            )
    return actions_list


def parse_runbook(path: Path) -> Runbook:
    """
    Parse one runbook file.

    Parameters
    ----------
    path : Path
        Markdown file with optional front matter.

    Returns
    -------
    runbook : Runbook
        Parsed runbook; the id falls back to one derived from the filename.
    """
    front_matter_dict, body = split_front_matter(path.read_text())
    return Runbook(
        runbook_id=front_matter_dict.get("id") or derive_runbook_id(path.name),
        title=extract_title(body),
        body=body,
        filename=path.name,
        alerts_list=list(front_matter_dict.get("alerts") or []),
        root_cause_category=front_matter_dict.get("root_cause_category"),
        allowed_actions_list=normalize_actions(front_matter_dict.get("allowed_actions") or []),
        verification_query=front_matter_dict.get("verification_query"),
    )


def load_runbooks(runbooks_dir: Path = RUNBOOKS_DIR) -> dict[str, Runbook]:
    """
    Load every runbook in a directory.

    Parameters
    ----------
    runbooks_dir : Path
        Directory of `*.md` runbooks.

    Returns
    -------
    runbook_dict : dict[str, Runbook]
        Runbooks keyed by id, in filename order.
    """
    runbook_dict: dict[str, Runbook] = {}
    for path in sorted(runbooks_dir.glob("*.md")):
        runbook = parse_runbook(path)
        if runbook.runbook_id in runbook_dict:
            raise ValueError(f"duplicate runbook id {runbook.runbook_id} in {path.name}")
        runbook_dict[runbook.runbook_id] = runbook
    return runbook_dict


def chunk_text(content: str) -> list[str]:
    """
    Split text into overlapping fixed-size chunks.

    Parameters
    ----------
    content : str
        Runbook body with the front matter removed.

    Returns
    -------
    chunks_list : list[str]
        Chunks of at most CHUNK_SIZE_CHARS characters, overlapping by CHUNK_OVERLAP_CHARS.
    """
    stride = CHUNK_SIZE_CHARS - CHUNK_OVERLAP_CHARS
    return [
        content[start : start + CHUNK_SIZE_CHARS]
        for start in range(0, len(content), stride)
        if content[start : start + CHUNK_SIZE_CHARS].strip()
    ]


def runbook_excerpt(body: str, max_chars: int) -> str:
    """
    Shorten a runbook for a prompt without touching its contraindications.

    Parameters
    ----------
    body : str
        Runbook body.
    max_chars : int
        Length above which the longest other section loses its last item, until the text fits.
        The headings and the contraindications stay even when they alone are longer.

    Returns
    -------
    excerpt : str
        The runbook, with a note in each shortened section and one when it names no
        contraindications.
    """
    # a section is its heading and its items; an item goes on over the indented lines below it
    sections_list = []
    for section in re.split(r"^(?=## )", body, flags=re.MULTILINE):
        heading, _, rest = section.strip().partition("\n")
        if heading:
            sections_list.append([heading, *(re.split(r"\n(?=\S)", rest) if rest else [])])
    warnings_list = [
        items for items in sections_list if items[0].lower().startswith(CONTRAINDICATIONS_START)
    ]
    others_list = [items for items in sections_list if items not in warnings_list]
    counts_list = [len(items) for items in others_list]

    while len("\n\n".join("\n".join(items) for items in sections_list)) > max_chars:
        shortenable_list = [items for items in others_list if len(items) > 1]
        if not shortenable_list:
            break
        max(shortenable_list, key=lambda items: len("\n".join(items))).pop()

    for items, count in zip(others_list, counts_list, strict=True):
        if len(items) < count:
            items.append(LEFT_OUT_NOTE)
    if not any(len(items) > 1 for items in warnings_list):
        sections_list.append([NO_CONTRAINDICATIONS_NOTE])
    return "\n\n".join("\n".join(items) for items in sections_list)
