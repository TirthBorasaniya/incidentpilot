"""Tests that the documentation, the make targets, the workflows and the results blocks agree."""

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
README = (REPO_ROOT / "README.md").read_text()
MAKEFILE = (REPO_ROOT / "Makefile").read_text()
DOC_FILES_LIST = ["README.md", "DECISIONS.md", "docs/architecture.md", "docs/runbook_authoring.md"]
# result stems written by the evaluation scripts
RESULT_STEMS_LIST = [
    "index_stats",
    "sandbox_fault_alerts_compose",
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
    """Every markdown link to a file in the repository points at a file that exists."""
    text = (REPO_ROOT / name).read_text()
    base = (REPO_ROOT / name).parent

    for target in re.findall(r"\]\(([^)#\s]+)\)", text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        assert (base / target).exists(), f"{name} links to missing {target}"


def test_every_make_target_the_documents_name_exists():
    """The commands in the README and the guides are real targets."""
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


def test_every_results_block_names_a_file_the_code_writes_and_is_empty():
    """A block is filled only from `results/{name}.json`, which a script must produce."""
    stems = re.findall(r"<!-- results:([a-z0-9_]+):start -->", README)
    sources = source_text()

    assert stems and set(stems) <= set(RESULT_STEMS_LIST)
    assert len(stems) == len(set(stems))
    for stem in stems:
        assert stem in sources, f"no script writes {stem}"
    for match in re.finditer(
        r"<!-- results:([a-z0-9_]+):start -->\n(.*?)<!-- results:\1:end -->", README, re.DOTALL
    ):
        assert match.group(2) == "", f"block {match.group(1)} is not empty"


def test_every_experiment_in_the_readme_has_its_results_block():
    """Each experiment that writes a results file shows it in a block."""
    stems = set(re.findall(r"<!-- results:([a-z0-9_]+):start -->", README))

    assert stems == set(RESULT_STEMS_LIST)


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


def test_no_workflow_runs_on_a_schedule_before_it_has_passed():
    """No workflow has a schedule trigger."""
    for name in ("ci.yml", "integration.yml", "pages.yml"):
        assert "schedule" not in workflow(name)[True]
