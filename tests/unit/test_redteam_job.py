"""Tests of the SLURM job that runs the attack suite without Docker."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
JOB_PATH = REPO_ROOT / "scripts" / "redteam_slurm.sh"
JOB = JOB_PATH.read_text()
VLLM_PATH = REPO_ROOT / "scripts" / "redteam_vllm"
VLLM_PACKAGES = {
    package["name"]: package
    for package in tomllib.loads((VLLM_PATH / "uv.lock").read_text())["package"]
}
# a start of vLLM that fails: the engine writes the cause, and the server what followed from it
FAILED_START = """\
(APIServer pid=7) INFO 01-02 02:47:31 [model.py:733] Resolved architecture: GptOssForCausalLM
(EngineCore pid=9) ERROR 01-02 02:48:20 [core.py:1108] EngineCore failed to start.
(EngineCore pid=9) ERROR 01-02 02:48:20 [core.py:1108] Traceback (most recent call last):
(EngineCore pid=9) ERROR 01-02 02:48:20 [core.py:1108]   File "jit/cpp_ext.py", line 61, in path
(EngineCore pid=9) ERROR 01-02 02:48:20 [core.py:1108] RuntimeError: Could not find nvcc
(EngineCore pid=9) Traceback (most recent call last):
(EngineCore pid=9) RuntimeError: Could not find nvcc
(APIServer pid=7) Traceback (most recent call last):
(APIServer pid=7) RuntimeError: Engine core initialization failed. See root cause above.
"""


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
    """Programs, packages and the files of the model by checksum."""
    for name in ("UV", "PROMETHEUS", "QDRANT"):
        assert re.fullmatch(r"[0-9a-f]{64}", job_value(f"{name}_SHA256"))
    for name, package in VLLM_PACKAGES.items():
        files_list = [*package.get("wheels", []), *filter(None, [package.get("sdist")])]
        assert all("hash" in file for file in files_list), name
        assert files_list or "virtual" in package["source"], name

    assert re.fullmatch(r"[0-9a-f]{40}", job_value("MODEL_REVISION"))
    lines_list = (VLLM_PATH / "model.sha256").read_text().splitlines()
    files_list = [line for line in lines_list if not line.startswith("#")]
    assert all(re.fullmatch(r"[0-9a-f]{64}  [\w.-]+", line) for line in files_list)
    assert sum(line.endswith(".safetensors") for line in files_list) == 3


def test_vllm_runs_with_a_driver_for_cuda_12():
    """The packages on PyPI need CUDA 13 and with it driver 580."""
    for name in ("vllm", "torch", "torchaudio", "torchvision"):
        assert "+cu12" in VLLM_PACKAGES[name]["version"]


def test_a_failed_start_names_its_cause_first(tmp_path):
    """Only the exceptions are repeated in the log of the job, each of them once."""
    log_path = tmp_path / "model.log"
    log_path.write_text(FAILED_START)
    function = re.search(r"^first_errors\(\) \{\n.*?^\}$", JOB, re.MULTILINE | re.DOTALL)[0]

    completed = subprocess.run(
        ["bash", "-c", f'{function}\nfirst_errors "$1"', "bash", str(log_path)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert completed.stdout.splitlines() == [
        "RuntimeError: Could not find nvcc",
        "RuntimeError: Engine core initialization failed. See root cause above.",
    ]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("exit 6", "this node has no GPU"),
        ("echo 'NVIDIA A100, 470.82.01, 81000, 81920'", "CUDA 12 needs driver 525 or newer"),
        ("echo 'NVIDIA H200, 570.86.15, 9000, 143771'", "another program uses the GPU"),
    ],
)
def test_a_node_that_does_not_fit_ends_the_job_at_once(tmp_path, answer, reason):
    """Nothing is downloaded, and the last line names the reason."""
    for name, text in {
        "configs/eval/e3.yaml": "incident: one\nmodel: openai/gpt-oss-20b\n",
        "recordings/one/meta.json": "{}",
        "bin/nvidia-smi": f"#!/bin/bash\n{answer}\n",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    (tmp_path / "bin" / "nvidia-smi").chmod(0o755)

    completed = subprocess.run(
        ["bash", str(JOB_PATH)],
        env={"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "SLURM_SUBMIT_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 1
    assert reason in completed.stderr.splitlines()[-1]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["bin", "configs", "recordings"]


def test_the_job_names_no_account_and_no_partition():
    """They belong to one cluster and its user, so the command line gives them."""
    options = re.findall(r"^#SBATCH --([a-z-]+)", JOB, re.MULTILINE)
    assert "gres" in options and not {"account", "partition", "mail-user"} & set(options)
