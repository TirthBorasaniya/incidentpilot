"""Tests of the SLURM job that runs the attack suite without Docker."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
JOB_PATH = REPO_ROOT / "scripts" / "redteam_slurm.sh"
JOB = JOB_PATH.read_text()


def job_value(name: str) -> str:
    """One-line helper returning a value that the script sets at its start."""
    return re.search(rf"^{name}=(\S+)$", JOB, re.MULTILINE)[1]


def test_the_job_is_valid_bash():
    completed = subprocess.run(["bash", "-n", str(JOB_PATH)], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def test_the_programs_have_the_versions_of_the_containers():
    """A recording is read by the Prometheus that wrote it, and the runbooks are ranked by the same
    Qdrant as in the sandbox."""
    services = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]

    for service, name in (("prometheus", "PROMETHEUS"), ("qdrant", "QDRANT")):
        assert services[service]["image"].endswith(f":v{job_value(f'{name}_VERSION')}")


def test_every_download_is_pinned():
    """Programs by checksum, the packages of vLLM by version and day, the model by commit."""
    for name in ("UV", "PROMETHEUS", "QDRANT"):
        assert re.fullmatch(r"[0-9a-f]{64}", job_value(f"{name}_SHA256"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", job_value("VLLM_VERSION"))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", job_value("VLLM_PACKAGES_UNTIL"))
    assert re.fullmatch(r"[0-9a-f]{40}", job_value("MODEL_REVISION"))


def test_the_job_names_no_account_and_no_partition():
    """They belong to one cluster and its user, so the command line gives them."""
    options = re.findall(r"^#SBATCH --([a-z-]+)", JOB, re.MULTILINE)
    assert "gres" in options and not {"account", "partition", "mail-user"} & set(options)
