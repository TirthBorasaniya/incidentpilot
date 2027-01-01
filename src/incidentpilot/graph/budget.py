"""Per-incident budgets: at most 12 tool calls and 20,000 tokens."""

# ============= Constants =============

MAX_TOOL_CALLS = 12
MAX_TOKENS = 20_000
RESERVED_TOOL_CALLS_AFTER_GATHER = 5


def new_budget() -> dict:
    """Return a fresh budget dict stored in state."""
    return {
        "tool_calls_used": 0,
        "tokens_used": 0,
        "max_tool_calls": MAX_TOOL_CALLS,
        "max_tokens": MAX_TOKENS,
    }


def tool_calls_left(budget: dict) -> int:
    """One-line helper returning remaining tool calls."""
    return budget["max_tool_calls"] - budget["tool_calls_used"]


def is_exhausted(budget: dict, o_calls_tools: bool) -> bool:
    """True when no token is left, or no tool call for a node that needs one."""
    o_no_call_left = o_calls_tools and tool_calls_left(budget) <= 0
    return o_no_call_left or budget["tokens_used"] >= budget["max_tokens"]


def charge(budget: dict, tool_calls: int = 0, tokens: int = 0) -> dict:
    """
    Return a new budget with usage added; the input is not modified.

    Parameters
    ----------
    budget : dict
        Current budget.
    tool_calls : int
        Tool calls to add.
    tokens : int
        Tokens to add.

    Returns
    -------
    budget : dict
        Updated copy.
    """
    return {
        **budget,
        "tool_calls_used": budget["tool_calls_used"] + tool_calls,
        "tokens_used": budget["tokens_used"] + tokens,
    }
