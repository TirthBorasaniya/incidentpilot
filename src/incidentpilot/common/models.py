"""Model configuration: per-node model choice, token limits, and cost accounting."""

from functools import lru_cache

from incidentpilot.common.config import load_config

# ============= Access =============


@lru_cache(maxsize=1)
def models_config() -> dict:
    """Return the parsed `configs/models.yaml`."""
    return load_config("models.yaml")


def node_model(node: str, override: str | None = None) -> str:
    """
    Resolve the model for a graph node.

    Parameters
    ----------
    node : str
        Node name such as `diagnose`.
    override : str | None
        Model forced for every node, used by the model comparison.

    Returns
    -------
    model : str
        Groq model id.
    """
    if override:
        return override
    nodes_dict = models_config()["nodes"]
    return nodes_dict.get(node, nodes_dict["default"])


def max_completion_tokens() -> int:
    """One-line helper returning the completion token limit of every node."""
    return int(models_config()["max_completion_tokens"])


def reasoning_effort(model: str) -> str | None:
    """One-line helper returning how much a model reasons, None for its own default."""
    return models_config()["reasoning_effort"].get(model)


def cost_usd(per_model_tokens: dict[str, dict[str, int]]) -> float:
    """
    Compute the cost of a run from token counts per model.

    Parameters
    ----------
    per_model_tokens : dict[str, dict[str, int]]
        `{model: {"prompt": int, "completion": int}}`.

    Returns
    -------
    cost : float
        USD, using `prices_per_million_tokens`; unknown models raise KeyError.
    """
    prices_dict = models_config()["prices_per_million_tokens"]
    return sum(
        tokens["prompt"] * prices_dict[model]["input"] / 1e6
        + tokens["completion"] * prices_dict[model]["output"] / 1e6
        for model, tokens in per_model_tokens.items()
    )
