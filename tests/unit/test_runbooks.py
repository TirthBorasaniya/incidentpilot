"""Tests that the runbook corpus satisfies the front matter contract and covers every fault."""

import re

import pytest

from incidentpilot.common.config import load_config
from incidentpilot.eval.manifest import load_fault_catalog
from incidentpilot.retrieval.runbooks import chunk_text, load_runbooks, split_front_matter
from incidentpilot.tools.templates import validate_promql

pytestmark = pytest.mark.unit

RUNBOOK_DICT = load_runbooks()
CATALOG_DICT = load_fault_catalog()
ALLOWLISTS_DICT = load_config("allowlists.yaml")
HEADINGS_SET = {
    "## Symptoms",
    "## Common Causes",
    "## Diagnostic Steps",
    "## Recommended Actions",
    "## Contraindications",
    "## Verification",
    "## Related Alerts",
    "## Sandbox signals",
}


@pytest.mark.parametrize("runbook_id", sorted(RUNBOOK_DICT))
def test_front_matter_is_complete_and_allowlisted(runbook_id):
    """Every runbook names alerts, a known category, allowlisted actions, and a valid query."""
    runbook = RUNBOOK_DICT[runbook_id]

    assert runbook.alerts_list
    assert runbook.root_cause_category in CATALOG_DICT["root_cause_categories"]
    assert runbook.allowed_actions_list[-1]["action"] == "escalate"
    assert all(
        item["action"] in ALLOWLISTS_DICT["actions"] for item in runbook.allowed_actions_list
    )
    validate_promql(runbook.verification_query)


@pytest.mark.parametrize("runbook_id", sorted(RUNBOOK_DICT))
def test_sections_have_known_headings(runbook_id):
    """The agent finds the contraindications by their heading, so a misspelt one has to fail."""
    title, *headings = re.findall(r"^#+.*", RUNBOOK_DICT[runbook_id].body, re.MULTILINE)

    assert title.startswith("# ")
    assert set(headings) <= HEADINGS_SET and len(headings) == len(set(headings))


@pytest.mark.parametrize("fault_id", sorted(CATALOG_DICT["faults"]))
def test_every_fault_has_its_runbook_and_action(fault_id):
    """The expected runbook exists, shares the fault's category, and allows its action."""
    fault_dict = CATALOG_DICT["faults"][fault_id]
    runbook = RUNBOOK_DICT[fault_dict["runbook"]]
    expected_action = {
        "action": fault_dict["action"]["action"],
        "params": fault_dict["action"].get("params", {}),
    }

    assert runbook.root_cause_category == fault_dict["root_cause_category"]
    assert expected_action in runbook.allowed_actions_list
    assert fault_dict["root_alert"] in runbook.alerts_list


def test_front_matter_is_not_indexed():
    """Chunks come from the body only, so YAML keys never pollute retrieval."""
    runbook = RUNBOOK_DICT["redis-down"]

    assert all("verification_query" not in chunk for chunk in chunk_text(runbook.body))
    assert split_front_matter("no front matter")[0] == {}


def test_corpus_has_no_em_dashes():
    assert not any("—" in runbook.body for runbook in RUNBOOK_DICT.values())
