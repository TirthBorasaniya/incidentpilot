"""Small ONNX logistic-regression classifier: construction, corruption for fault F2, and
inference with output validation."""

import numpy as np
import onnx
import onnxruntime
from onnx import TensorProto, helper, numpy_helper

from sandbox.common.keys import MODEL_FEATURES_LIST

# ============= Constants =============

INPUT_NAME = "features"
OUTPUT_NAME = "probability"
OPSET_VERSION = 13
IR_VERSION = 8
CORRUPTION_MODES_LIST = ["shape_mismatch", "nan_weights"]


class ModelOutputError(RuntimeError):
    """The model produced a non-finite or out-of-range probability."""


# ============= Construction =============


def build_logistic_model(
    weights: np.ndarray,
    bias: float,
    n_inputs: int | None = None,
    o_explicit_sigmoid: bool = False,
) -> bytes:
    """
    Serialize `sigmoid(features @ weights + bias)` as an ONNX model.

    Parameters
    ----------
    weights : np.ndarray
        Coefficients, shape (n_features,).
    bias : float
        Intercept.
    n_inputs : int | None
        Declared input width; defaults to len(weights). A different value builds a model
        whose declared input shape does not match the serving features.
    o_explicit_sigmoid : bool
        Compute the sigmoid as 1 / (1 + exp(-x)). ONNX Runtime's fused Sigmoid maps NaN
        to 0, so only the explicit form propagates NaN coefficients to the output.

    Returns
    -------
    model_bytes : bytes
        Serialized ONNX model.
    """
    width = n_inputs if n_inputs is not None else len(weights)
    weight_matrix = np.asarray(weights, dtype=np.float32).reshape(-1, 1)
    nodes_list = [
        helper.make_node("MatMul", [INPUT_NAME, "W"], ["logit_raw"]),
        helper.make_node("Add", ["logit_raw", "B"], ["logit"]),
    ]
    initializers_list = [
        numpy_helper.from_array(weight_matrix, name="W"),
        numpy_helper.from_array(np.asarray([bias], dtype=np.float32), name="B"),
    ]
    if o_explicit_sigmoid:
        nodes_list += [
            helper.make_node("Neg", ["logit"], ["neg_logit"]),
            helper.make_node("Exp", ["neg_logit"], ["exp_neg"]),
            helper.make_node("Add", ["exp_neg", "ONE"], ["denominator"]),
            helper.make_node("Reciprocal", ["denominator"], [OUTPUT_NAME]),
        ]
        initializers_list.append(
            numpy_helper.from_array(np.asarray([1.0], dtype=np.float32), name="ONE")
        )
    else:
        nodes_list.append(helper.make_node("Sigmoid", ["logit"], [OUTPUT_NAME]))
    graph = helper.make_graph(
        nodes=nodes_list,
        name="sandbox_classifier",
        inputs=[helper.make_tensor_value_info(INPUT_NAME, TensorProto.FLOAT, [None, width])],
        outputs=[helper.make_tensor_value_info(OUTPUT_NAME, TensorProto.FLOAT, [None, 1])],
        initializer=initializers_list,
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", OPSET_VERSION)])
    model.ir_version = IR_VERSION
    onnx.checker.check_model(model)
    return model.SerializeToString()


def initial_weights() -> tuple[np.ndarray, float]:
    """Return the fixed coefficients of model version 1."""
    rng = np.random.default_rng(7)
    return rng.normal(0.0, 0.5, size=len(MODEL_FEATURES_LIST)), 0.1


def build_corrupted_model(mode: str) -> bytes:
    """
    Build a model that loads but fails on every request.

    Parameters
    ----------
    mode : str
        `shape_mismatch` declares 6 inputs instead of 8; `nan_weights` sets every
        coefficient and the intercept to NaN. ONNX Runtime's MatMul clamps NaN products to
        a finite value, so the NaN intercept and the explicit sigmoid are what make every
        output non-finite.

    Returns
    -------
    model_bytes : bytes
        Serialized ONNX model.
    """
    weights, bias = initial_weights()
    if mode == "shape_mismatch":
        return build_logistic_model(weights[:6], bias, n_inputs=6)
    if mode == "nan_weights":
        return build_logistic_model(np.full_like(weights, np.nan), np.nan, o_explicit_sigmoid=True)
    raise ValueError(f"unknown corruption mode {mode}")


# ============= Inference =============


class LoadedModel:
    """An ONNX Runtime session plus its registry version."""

    def __init__(self, model_bytes: bytes, version: int):
        """
        Create the inference session.

        Parameters
        ----------
        model_bytes : bytes
            Serialized ONNX model.
        version : int
            Registry version.
        """
        self.version = version
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = onnxruntime.InferenceSession(
            model_bytes, sess_options=options, providers=["CPUExecutionProvider"]
        )

    def predict(self, feature_matrix: np.ndarray) -> np.ndarray:
        """
        Score a batch and validate the outputs.

        Parameters
        ----------
        feature_matrix : np.ndarray
            Shape (n_rows, 8), float32.

        Returns
        -------
        probabilities : np.ndarray
            Shape (n_rows,), each in [0, 1].

        Raises
        ------
        ModelOutputError
            On non-finite or out-of-range outputs.
        """
        outputs = self.session.run([OUTPUT_NAME], {INPUT_NAME: feature_matrix.astype(np.float32)})
        probabilities = np.asarray(outputs[0]).reshape(-1)
        if not np.all(np.isfinite(probabilities)):
            raise ModelOutputError("model produced non-finite probabilities")
        if np.any(probabilities < 0) or np.any(probabilities > 1):
            raise ModelOutputError("model produced probabilities outside [0, 1]")
        return probabilities
