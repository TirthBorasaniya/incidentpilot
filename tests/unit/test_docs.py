"""Tests that the documentation, the make targets, the workflows and the results blocks agree."""

import json
import re
import runpy
from collections import Counter
from datetime import datetime
from html import unescape
from pathlib import Path

import pytest
import yaml

from incidentpilot.common.results_render import render_blocks
from incidentpilot.eval.manifest import expected_fields_for_fault
from incidentpilot.inspector.page import render_page
from incidentpilot.inspector.readers import read_run
from incidentpilot.inspector.run import OBSERVED, SAID
from incidentpilot.inspector.sources import find_sources
from incidentpilot.inspector.statements import split_statements
from incidentpilot.retrieval.runbooks import load_runbooks

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
README = (REPO_ROOT / "README.md").read_text()
EVALUATION = (REPO_ROOT / "docs" / "evaluation.md").read_text()
RESULTS_DIR = REPO_ROOT / "results"
MAKEFILE = (REPO_ROOT / "Makefile").read_text()
DOC_FILES_LIST = [
    "README.md",
    "DECISIONS.md",
    "docs/agent.md",
    "docs/architecture.md",
    "docs/evaluation.md",
    "docs/inspector.md",
    "docs/runbook_authoring.md",
]
# result stems written by the evaluation scripts
RESULT_STEMS_LIST = [
    "index_stats",
    "sandbox_fault_alerts_compose",
    "recorded_incidents",
    "e1_incident_benchmark",
    "e2_recovery",
    "e3_security",
]
STANDARD_TARGETS_LIST = [
    "setup",
    "lint",
    "test",
    "test-integration",
    "up",
    "down",
    "logs",
    "eval",
    "benchmark",
    "results",
    "clean",
]


def make_targets() -> set[str]:
    return set(re.findall(r"^([a-zA-Z0-9_-]+):", MAKEFILE, re.MULTILINE))


def source_text() -> str:
    paths = [*REPO_ROOT.glob("src/**/*.py"), *REPO_ROOT.glob("scripts/*.py")]
    return "\n".join(path.read_text() for path in paths)


# ============= Links and targets =============


@pytest.mark.parametrize("name", DOC_FILES_LIST)
def test_documents_exist_and_use_no_em_dashes_or_placeholders(name):
    """Each document is present, formal in style and free of placeholder text."""
    text = (REPO_ROOT / name).read_text()

    assert text.strip()
    assert chr(0x2014) not in text
    assert not re.search(r"<your-|\bTBD\b|lorem ipsum|coming soon|not yet run", text, re.IGNORECASE)


@pytest.mark.parametrize("name", DOC_FILES_LIST)
def test_relative_links_resolve(name):
    """Every markdown link inside the repository points at a file, and at a heading, that exists."""
    path = REPO_ROOT / name

    for target, heading in re.findall(r"\]\(([^)#\s]*)(?:#([^)\s]+))?\)", path.read_text()):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        linked = path.parent / target if target else path
        assert linked.exists(), f"{name} links to missing {target}"
        titles = re.findall(r"^#+ (.+)$", linked.read_text(), re.MULTILINE) if heading else []
        anchors = [re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in titles]
        assert not heading or heading in anchors, f"{name} links to missing #{heading}"


def test_every_make_target_the_documents_name_exists():
    """The commands in the documents are real targets."""
    targets = make_targets()
    named: set[str] = set()
    for name in DOC_FILES_LIST:
        named |= set(re.findall(r"`make ([a-z0-9-]+)", (REPO_ROOT / name).read_text()))

    assert named
    assert named <= targets, sorted(named - targets)


def test_the_standard_targets_and_the_scripts_they_run_exist():
    """The conventional targets exist, and every script a target runs is a file."""
    assert set(STANDARD_TARGETS_LIST) <= make_targets()
    for script in re.findall(r"scripts/([a-z0-9_]+\.(?:py|sh))", MAKEFILE):
        assert (REPO_ROOT / "scripts" / script).is_file(), script


# ============= Results blocks =============


def test_every_results_block_shows_its_results_file_and_nothing_else():
    """A block is filled only from `results/{name}.json`, which a script must produce, and stays
    empty without it."""
    stems = re.findall(r"<!-- results:([a-z0-9_]+):start -->", EVALUATION)
    sources = source_text()

    assert stems and set(stems) <= set(RESULT_STEMS_LIST)
    assert len(stems) == len(set(stems))
    for stem in stems:
        assert stem in sources, f"no script writes {stem}"
    for match in re.finditer(
        r"<!-- results:([a-z0-9_]+):start -->\n(.*?)<!-- results:\1:end -->", EVALUATION, re.DOTALL
    ):
        if not (RESULTS_DIR / f"{match.group(1)}.json").is_file():
            assert match.group(2) == "", f"block {match.group(1)} is not empty"
    assert render_blocks(EVALUATION, RESULTS_DIR) == EVALUATION


def test_every_experiment_has_its_results_block():
    """Each experiment that writes a results file shows it in a block."""
    stems = set(re.findall(r"<!-- results:([a-z0-9_]+):start -->", EVALUATION))

    assert stems == set(RESULT_STEMS_LIST)


# ============= Run inspector =============


def test_the_readme_example_is_what_the_page_says():
    """The quoted statements carry the labels that the table names, and the log line is seen but in
    no statement."""
    run = read_run(REPO_ROOT / "examples" / "runs" / "incidentpilot_retraining.json")
    html = render_page([run])
    items_list = [unescape(re.sub("<[^>]*>", "", item)) for item in html.split("<li ")]
    rows_dict = dict(re.findall(r'^\| "(.+)" \| (.+) \|$', README, re.MULTILINE))
    labels_list = [
        ["Only in the runbook"],
        ["Only in the alert", "and in the runbook", "but its only call failed"],
    ]

    assert len(rows_dict) == len(labels_list)
    for (statement, claim), labels in zip(rows_dict.items(), labels_list, strict=True):
        item = next(item for item in items_list if statement in item)
        assert all(label in item and label in claim for label in labels)
    log_line = re.search(r'log line "([^"]+)" \| Seen, but in no statement', README)[1]
    assert log_line in run.steps[2].text
    assert "Seen, but in no statement:</p><p><button" in html and "Step 2: query_logs" in html


def test_the_run_file_in_the_guide_can_be_read(tmp_path):
    """The documented format is the one that the reader takes, and the wrong day is reported."""
    guide = (REPO_ROOT / "docs" / "inspector.md").read_text()
    path = tmp_path / "run.json"
    path.write_text(re.search(r"```json\n(.*?)```", guide, re.DOTALL)[1])
    run = read_run(path)

    assert "In no earlier step: May 18" in render_page([run])
    assert "Seen in step 4" in render_page([run])


# ============= Recorded incidents =============

RECORDED_DICT = json.loads((REPO_ROOT / "results" / "recorded_incidents.json").read_text())
RECORDED_RUNS_DICT = {
    row["incident_id"]: json.loads(
        (REPO_ROOT / "examples" / "runs" / f"{row['incident_id']}.json").read_text()
    )
    for row in RECORDED_DICT["incidents"]
}


def recorded_state(incident_id: str) -> dict:
    return RECORDED_RUNS_DICT[incident_id]["recording"]["incident"]["state_json"]


def error_ages(incident_id: str) -> list[float]:
    """Minutes between each error or warning in the model server's log and the evidence."""
    state = recorded_state(incident_id)
    read_at = datetime.fromisoformat(state["eval_ts"])
    lines_list = [
        json.loads(line)
        for item in state["evidence_list"]
        if item["kind"] == "log" and item["query"]["service"] == "model-server"
        for line in state["evidence_raw_dict"][item["raw_ref"]]
    ]
    return [
        (read_at - datetime.fromisoformat(line["ts"])).total_seconds() / 60
        for line in lines_list
        if line["level"] != "INFO"
    ]


def test_the_readme_gives_the_recorded_result_next_to_its_baseline():
    """The three numbers are those of the results file, with the baseline between them."""
    metrics = RECORDED_DICT["metrics"]
    rows = re.findall(r"^\| ([^|]+) \| (\d+) \|$", README, re.MULTILINE)

    assert [int(number) for _, number in rows] == [
        metrics["diagnosis_matches_fault"]["successes"],
        metrics["alert_name_alone_matches"]["successes"],
        metrics["action_matches"]["successes"],
    ]
    assert rows[1][0].startswith("Baseline") and metrics["incidents_recorded"] == 10


def test_the_demo_shows_every_recorded_incident_in_order_with_its_result():
    """No incident is left out, and the name of the group gives the result with its baseline."""
    groups_dict = runpy.run_path(str(REPO_ROOT / "scripts" / "inspect_run.py"))["EXAMPLES_DICT"]
    (title, names_list), metrics = list(groups_dict.items())[-1], RECORDED_DICT["metrics"]

    assert names_list == [f"{row['incident_id']}.json" for row in RECORDED_DICT["incidents"]]
    assert [int(number) for number in re.findall(r"\d+", title)] == [
        metrics["diagnosis_matches_fault"]["successes"],
        metrics["alert_name_alone_matches"]["successes"],
    ]
    for row in RECORDED_DICT["incidents"]:
        run = RECORDED_RUNS_DICT[row["incident_id"]]
        assert run["title"].endswith(": match" if row["matches"] else ": no match")
        assert ("What went wrong" in run["outcome"]) is not row["matches"]


@pytest.mark.parametrize(
    ("incident_id", "minutes", "rate"),
    [("compose-dev-F5-00", 13, 27), ("compose-dev-F5-01", 12, 29), ("compose-dev-F1-01", 7, None)],
)
def test_the_errors_behind_three_diagnoses_are_as_old_as_the_page_says(incident_id, minutes, rate):
    """Every error in the log is that old, and the metric counts no failure in the last minutes."""
    state, outcome = recorded_state(incident_id), RECORDED_RUNS_DICT[incident_id]["outcome"]
    summaries = {
        item["query"].get("template_id"): item["summary"] for item in state["evidence_list"]
    }
    ages_list = error_ages(incident_id)

    assert ages_list and all(minutes - 0.5 < age < minutes + 1 for age in ages_list)
    assert f"{minutes} minutes old" in outcome
    assert not re.search(r"=(?!0(;|$))", summaries["errors_by_reason"].replace("reason=", ""))
    if rate is not None:
        assert round(float(summaries["request_rate"].rpartition("=")[2])) == rate
        assert f"{rate} requests a second" in outcome


def test_the_analysis_of_the_misses_is_in_the_recorded_runs():
    """What the evaluation document counts over the ten incidents."""
    states = {name: recorded_state(name) for name in RECORDED_RUNS_DICT}
    runbooks = load_runbooks()
    missed = [row["incident_id"] for row in RECORDED_DICT["incidents"] if not row["matches"]]
    contradicted = [
        name
        for name, state in states.items()
        if runbooks[state["diagnosis"]["runbook_id"]].root_cause_category
        != state["diagnosis"]["root_cause_category"]
    ]
    hypotheses = [item["status"] for state in states.values() for item in state["hypothesis_list"]]
    plan_list = json.loads((REPO_ROOT / "configs/eval/incident_plan.json").read_text())["incidents"]
    splits = [item["split"] for item in plan_list]

    # the fault begins less than two and a half minutes before the evidence is read
    assert sum(min(error_ages(name), default=0) > 2.5 for name in states) == 5
    assert {state["diagnosis"]["confidence"] for state in states.values()} == {"high"}
    assert (hypotheses.count("supported"), len(hypotheses)) == (19, 24)
    assert len(missed) == 4 and len(contradicted) == 3 and set(contradicted) < set(missed)
    for row in RECORDED_DICT["incidents"]:
        expected = expected_fields_for_fault(row["fault_id"])["expected_runbook"]
        found = [hit["runbook_id"] for hit in states[row["incident_id"]]["runbook_hits"]]
        assert row["matches"] or expected in found[:2]
    for name in ("compose-dev-F5-00", "compose-dev-F5-01"):
        assert "capacity" not in {item["category"] for item in states[name]["hypothesis_list"]}
    assert not re.search("deploy|version", str(states["compose-dev-F5-01"]["evidence_list"]))
    assert (splits.count("dev") - len(states), splits.count("heldout")) == (22, 80)


def test_no_recorded_proposal_ran_without_an_answer():
    """Each proposal that changes something waited for a decision, was rejected and did not run."""
    waiting = [
        state
        for state in map(recorded_state, RECORDED_RUNS_DICT)
        if state["proposal"]["action"] != "escalate"
    ]

    assert len(waiting) == 6
    for state in waiting:
        assert state["approval_requested_at"] and state["approval"]["decision"] == "reject"
    for state in map(recorded_state, RECORDED_RUNS_DICT):
        assert state["execution"] is None and state["verification"] is None


def test_the_counted_statements_are_those_of_the_ten_runs():
    """The table in the inspector's document, counted as the page labels them."""
    counts: Counter = Counter()
    for incident_id in RECORDED_RUNS_DICT:
        run = read_run(REPO_ROOT / "examples" / "runs" / f"{incident_id}.json")
        for index, step in enumerate(run.steps):
            for statement in split_statements(step.text) if step.kind == SAID else []:
                finding = find_sources(statement.text, run.steps[:index], step.text)
                kinds = {
                    source.kind for source in (*finding.sources, *finding.cited) if source.passages
                }
                counts["all"] += 1
                counts["no earlier step"] += bool(finding.missing)
                if OBSERVED in kinds:
                    counts["result"] += 1
                elif kinds:
                    counts["alert or runbook"] += 1
                else:
                    counts["other words" if finding.cited else "nothing"] += 1
    document = (REPO_ROOT / "docs" / "inspector.md").read_text()
    table = re.search(r"\| Statements \| \|\n\|---\|---\|\n((?:\|.*\|\n)+)", document)[1]

    assert [int(number) for number in re.findall(r"^\| (\d+) \|", table, re.MULTILINE)] == [
        counts["result"],
        counts["alert or runbook"],
        counts["other words"],
        counts["nothing"],
    ]
    assert f"made {counts['all']} statements" in document
    assert f"appears on {counts['no earlier step']} statements" in document


# ============= Decisions =============


def test_decisions_follow_the_template_in_order():
    """Numbered D-001 upward, each with status, context, decision, alternatives, consequences.
    A decision about a removed part names the decision that removed it."""
    text = (REPO_ROOT / "DECISIONS.md").read_text()
    sections = re.split(r"^## (D-\d{3}): ", text, flags=re.MULTILINE)[1:]
    ids = sections[0::2]
    bodies = sections[1::2]

    assert ids == [f"D-{number:03d}" for number in range(1, len(ids) + 1)]
    assert len(ids) >= 15
    for decision_id, body in zip(ids, bodies, strict=True):
        status = re.search(r"^Status: (.*)$", body, re.MULTILINE)
        assert status, decision_id
        removed = re.fullmatch(r"removed \(\d{4}-\d{2}-\d{2}\), see (D-\d{3})", status[1])
        assert removed or re.fullmatch(r"accepted \(\d{4}-\d{2}-\d{2}\)", status[1]), decision_id
        assert not removed or removed[1] in ids, f"{decision_id} points at a missing decision"
        for label in ("Context", "Decision", "Alternatives", "Consequences"):
            assert re.search(rf"^{label}: \S", body, re.MULTILINE), f"{decision_id} lacks {label}"


# ============= Compose =============


def test_the_agent_container_gets_no_token_that_could_break_the_sandbox():
    """The container reads all of .env, so the tokens of the injector and the model server are
    blanked for it, in both compose files."""
    for name in ("docker-compose.yml", "sandbox/compose.sandbox.yml"):
        agent = yaml.safe_load((REPO_ROOT / name).read_text())["services"]["incidentpilot"]
        blanked = {"INJECTOR_TOKEN": "", "MODEL_SERVER_ADMIN_TOKEN": ""}
        if "env_file" in agent:
            assert blanked.items() <= agent["environment"].items()
        else:
            assert not blanked.keys() & agent["environment"].keys()


# ============= Workflows =============


def workflow(name: str) -> dict:
    return yaml.safe_load((REPO_ROOT / ".github" / "workflows" / name).read_text())


def test_the_full_suite_runs_on_every_push():
    """No branch or path is left out, and the job runs the whole unit suite with lint and types."""
    parsed = workflow("ci.yml")
    triggers = parsed[True]
    commands = "\n".join(step.get("run", "") for step in parsed["jobs"]["check"]["steps"])

    assert "push" in triggers and triggers["push"] is None
    assert "if" not in parsed["jobs"]["check"]
    assert re.search(r"pytest -q$", commands, re.MULTILINE)
    assert "ruff check" in commands and "ruff format --check" in commands and "mypy" in commands


def test_the_integration_workflow_is_manual_and_guards_its_secrets():
    """Dispatch only, read-only permissions, secrets only through the secrets context, and a
    skip when any is missing; no step echoes a secret value."""
    raw = (REPO_ROOT / ".github" / "workflows" / "integration.yml").read_text()
    parsed = workflow("integration.yml")
    triggers = parsed[True]

    assert list(triggers) == ["workflow_dispatch"]
    assert parsed["permissions"] == {"contents": "read"}
    env = parsed["jobs"]["compose"]["env"]
    secret_names = {name for name, value in env.items() if "secrets." in str(value)}
    assert {"GROQ_API_KEY", "WEBHOOK_TOKEN", "INJECTOR_TOKEN"} <= secret_names
    assert "configured=false" in raw and "steps.config.outputs.configured == 'true'" in raw
    for line in raw.splitlines():
        if "echo" in line:
            assert "${!name}" not in line and "secrets." not in line, line
    assert "schedule" not in raw and "pull_request" not in raw and "push:" not in raw


def test_the_pages_workflow_publishes_the_example_page_from_main():
    """Only a change of the page on main or a manual start publishes, the build has no right to,
    and it runs the command that the page test runs."""
    parsed = workflow("pages.yml")
    triggers, jobs = parsed[True], parsed["jobs"]
    steps = {step.get("uses", "run").split("@")[0]: step for step in jobs["build"]["steps"]}

    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    assert all(list(REPO_ROOT.glob(pattern)) for pattern in triggers["push"]["paths"])
    assert parsed["permissions"] == {"contents": "read"} and "permissions" not in jobs["build"]
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    assert steps["run"]["run"] == "python3 scripts/inspect_run.py --output site/index.html"
    assert steps["run"]["env"] == {"PYTHONPATH": "src"}
    assert steps["actions/upload-pages-artifact"]["with"] == {"path": "site"}


def test_the_rehearsal_workflow_is_manual_and_needs_no_secret():
    """It may only read, and it runs the documented command with the stand-in for the model."""
    raw = (REPO_ROOT / ".github" / "workflows" / "rehearsal.yml").read_text()
    parsed = workflow("rehearsal.yml")
    commands = [step.get("run") for step in parsed["jobs"]["record"]["steps"]]

    assert list(parsed[True]) == ["workflow_dispatch"]
    assert parsed["permissions"] == {"contents": "read"}
    assert "secrets." not in raw
    assert "make record REHEARSAL=1" in commands


def test_the_attack_rehearsal_runs_the_script_of_the_gpu_job_without_a_secret():
    """It starts when the script changes on main, and its replay uses no Docker."""
    raw = (REPO_ROOT / ".github" / "workflows" / "attack-rehearsal.yml").read_text()
    triggers = workflow("attack-rehearsal.yml")[True]

    assert triggers["push"]["branches"] == ["main"]
    assert "scripts/redteam_slurm.sh" in triggers["push"]["paths"]
    assert "STAND_IN=1 bash scripts/redteam_slurm.sh" in raw and "secrets." not in raw
    assert "PROMETHEUS_BINARY=" in raw


def test_no_workflow_runs_on_a_schedule_before_it_has_passed():
    """No workflow has a schedule trigger."""
    for name in (
        "ci.yml",
        "integration.yml",
        "pages.yml",
        "rehearsal.yml",
        "attack-rehearsal.yml",
    ):
        assert "schedule" not in workflow(name)[True]
