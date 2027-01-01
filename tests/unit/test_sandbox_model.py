"""Tests for the sandbox model, registry, PSI, environment parsing and memory readers."""

import numpy as np
import pytest

from sandbox.common.env import ConfigValueError, env_int
from sandbox.drift_monitor.psi import compute_psi, psi_against_standard_normal
from sandbox.model_server.memory import container_memory
from sandbox.model_server.model import (
    LoadedModel,
    ModelOutputError,
    build_corrupted_model,
    build_logistic_model,
    initial_weights,
)
from sandbox.model_server.registry import ModelRegistry, RegistryError

pytestmark = pytest.mark.unit


# ============= Model =============


def test_logistic_model_scores_in_unit_interval():
    """The ONNX model matches sigmoid(xw + b) and outputs probabilities."""
    weights, bias = initial_weights()
    model = LoadedModel(build_logistic_model(weights, bias), version=1)
    features = np.random.default_rng(0).normal(size=(5, 8)).astype(np.float32)

    probabilities = model.predict(features)

    expected = 1 / (1 + np.exp(-(features @ weights + bias)))
    assert probabilities == pytest.approx(expected, abs=1e-5)


def test_shape_mismatch_model_fails_on_serving_features():
    """The F2 shape corruption loads but rejects 8-feature input."""
    model = LoadedModel(build_corrupted_model("shape_mismatch"), version=2)

    with pytest.raises(Exception):  # noqa: B017
        model.predict(np.zeros((1, 8), dtype=np.float32))


def test_nan_weight_model_raises_output_error():
    """The F2 NaN corruption produces non-finite outputs, which are rejected."""
    model = LoadedModel(build_corrupted_model("nan_weights"), version=2)

    with pytest.raises(ModelOutputError):
        model.predict(np.ones((1, 8), dtype=np.float32))


def test_unknown_corruption_mode_rejected():
    with pytest.raises(ValueError):
        build_corrupted_model("bitflip")


# ============= Registry =============


def test_registry_activate_and_roll_back(tmp_path):
    """Activation appends to history; `previous` returns to the prior version."""
    registry = ModelRegistry(tmp_path)
    first = registry.register(b"one", source="initial", o_activate=True)
    second = registry.register(b"two", source="fault-injector")
    registry.activate(second)

    assert registry.active_version() == second
    assert registry.activate("previous") == first
    assert registry.read_active() == (first, b"one")


def test_a_rollback_after_a_replaced_deploy_brings_the_bad_version_back(tmp_path):
    """`previous` is the version before the last switch. docs/agent.md lists this as a limit."""
    registry = ModelRegistry(tmp_path)
    good = registry.register(b"good", source="initial", o_activate=True)
    bad = registry.register(b"bad", source="fault-injector", o_activate=True)
    registry.activate(good)

    assert registry.activate("previous") == bad


def test_registry_rejects_missing_version_and_empty_rollback(tmp_path):
    registry = ModelRegistry(tmp_path)
    registry.register(b"one", source="initial", o_activate=True)

    with pytest.raises(RegistryError):
        registry.activate(9)
    with pytest.raises(RegistryError):
        registry.activate("previous")


# ============= PSI =============


def test_psi_identical_distributions_is_zero():
    assert compute_psi(np.array([10, 20, 30]), np.array([1, 2, 3])) == pytest.approx(0.0)


def test_psi_of_standard_normal_sample_is_small_and_shift_is_large():
    """No drift stays well below 0.2; a one-sigma shift exceeds it."""
    rng = np.random.default_rng(1)

    assert psi_against_standard_normal(rng.normal(0, 1, 5000)) < 0.05
    assert psi_against_standard_normal(rng.normal(1.0, 1, 500)) > 0.2
    assert psi_against_standard_normal(np.array([])) == 0.0


# ============= Environment parsing =============


@pytest.mark.parametrize("bad_value", ["thirty", "-5", "0x1e", ""])
def test_env_int_rejects_the_f9_bad_values(bad_value, monkeypatch):
    """Every malformed interval fails validation instead of being coerced."""
    monkeypatch.setenv("REFRESH_INTERVAL_SECONDS", bad_value)

    with pytest.raises(ConfigValueError):
        env_int("REFRESH_INTERVAL_SECONDS", 30, 5, 3600)


def test_env_int_accepts_valid_and_default(monkeypatch):
    monkeypatch.setenv("REFRESH_INTERVAL_SECONDS", "45")
    assert env_int("REFRESH_INTERVAL_SECONDS", 30, 5, 3600) == 45
    monkeypatch.delenv("REFRESH_INTERVAL_SECONDS")
    assert env_int("REFRESH_INTERVAL_SECONDS", 30, 5, 3600) == 30


# ============= Memory =============


def test_cgroup_v2_reading(tmp_path):
    (tmp_path / "memory.current").write_text("1000\n")
    (tmp_path / "memory.max").write_text("4000\n")

    assert container_memory(tmp_path, tmp_path / "v1") == (1000, 4000)


def test_cgroup_unlimited_and_v1_fallback(tmp_path):
    v1_dir = tmp_path / "v1"
    v1_dir.mkdir()
    (v1_dir / "memory.usage_in_bytes").write_text("500")
    (v1_dir / "memory.limit_in_bytes").write_text(str(2**63 - 1))

    assert container_memory(tmp_path / "absent", v1_dir) == (500, None)
