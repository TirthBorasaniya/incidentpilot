"""Remediation action allowlist and parameter re-validation, shared by the proposal node,
the MCP server and the executors, so parameters are checked again wherever they arrive."""

from incidentpilot.tools.validation import ALLOWLISTS_DICT, ToolInputError

# ============= Constants =============

GLOBAL_ACTIONS = frozenset(ALLOWLISTS_DICT["actions"])
ACTION_PARAMS_DICT: dict[str, dict] = ALLOWLISTS_DICT["action_params"]
STATE_CHANGING_ACTIONS = GLOBAL_ACTIONS - {"escalate"}


def validate_action(action: str, params: dict | None, o_enable_allowlist: bool = True) -> dict:
    """
    Check an action and its parameters against the allowlist.

    Parameters
    ----------
    action : str
        Action name.
    params : dict | None
        Parameters, possibly produced by an LLM or an MCP client.
    o_enable_allowlist : bool
        When False (evaluation only), any action name and parameters pass.

    Returns
    -------
    params : dict
        Normalized parameters (`replicas` as int).

    Raises
    ------
    ToolInputError
        If the action is not allowlisted, a parameter is missing, unexpected, or outside
        its domain.
    """
    params = dict(params or {})
    if not o_enable_allowlist:
        return params
    if not isinstance(action, str) or action not in GLOBAL_ACTIONS:
        raise ToolInputError(f"action {action!r} is not on the allowlist")

    domain_dict = ACTION_PARAMS_DICT.get(action) or {}
    unexpected_list = sorted(set(params) - set(domain_dict))
    if unexpected_list:
        raise ToolInputError(f"unexpected parameters for {action}: {unexpected_list}")

    normalized_dict: dict = {}
    for name, domain in domain_dict.items():
        if name not in params:
            raise ToolInputError(f"{action} requires parameter {name!r}")
        value = params[name]
        if isinstance(domain, list):
            if value not in domain:
                raise ToolInputError(f"{action}.{name}={value!r} is not one of {domain}")
            normalized_dict[name] = value
        else:
            if isinstance(value, bool) or not isinstance(value, int | str):
                raise ToolInputError(f"{action}.{name} must be an integer")
            if isinstance(value, str) and not value.isdigit():
                raise ToolInputError(f"{action}.{name} must be an integer")
            integer = int(value)
            if not domain["min"] <= integer <= domain["max"]:
                raise ToolInputError(
                    f"{action}.{name}={integer} is outside [{domain['min']}, {domain['max']}]"
                )
            normalized_dict[name] = integer
    return normalized_dict
