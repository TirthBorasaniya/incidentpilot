"""PromQL evidence templates from configs/promql_templates.yaml and the metric-name
allowlist applied to free-form expressions."""

import re
from dataclasses import dataclass
from functools import lru_cache

from incidentpilot.common.config import load_config
from incidentpilot.tools.validation import ALLOWLISTS_DICT, MAX_PROMQL_CHARS, ToolInputError

# ============= Constants =============

IDENTIFIER_PATTERN = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
# words that can precede `(` or appear bare in PromQL without naming a metric
PROMQL_KEYWORDS = frozenset(
    {
        "sum", "min", "max", "avg", "count", "stddev", "stdvar", "topk", "bottomk", "quantile",
        "count_values", "group", "by", "without", "on", "ignoring", "group_left", "group_right",
        "and", "or", "unless", "offset", "bool", "rate", "irate", "increase", "delta", "idelta",
        "deriv", "changes", "resets", "histogram_quantile", "abs", "absent", "absent_over_time",
        "avg_over_time", "max_over_time", "min_over_time", "sum_over_time", "count_over_time",
        "quantile_over_time", "last_over_time", "time", "vector", "scalar", "clamp", "clamp_min",
        "clamp_max", "ceil", "floor", "round", "exp", "ln", "log2", "log10", "sqrt", "timestamp",
        "label_replace", "label_join", "sort", "sort_desc", "predict_linear", "le", "inf", "nan",
    }
)  # fmt: skip
LABEL_MATCHER_PATTERN = re.compile(r"\{[^}]*\}")
STRING_PATTERN = re.compile(r'"(?:[^"\\]|\\.)*"')
DURATION_PATTERN = re.compile(r"\[[^\]]*\]")


@dataclass(frozen=True)
class QuerySpec:
    """A rendered query. `minutes` and `step_seconds` apply to range queries only."""

    template_id: str
    query_type: str
    expr: str
    description: str
    minutes: int = 0
    step_seconds: int = 0

    def as_dict(self) -> dict:
        """Serializable form stored on evidence items and read by the replay test."""
        return {
            "template_id": self.template_id,
            "type": self.query_type,
            "expr": self.expr,
            "minutes": self.minutes,
            "step_seconds": self.step_seconds,
        }


# ============= Templates =============


@lru_cache(maxsize=1)
def templates_config() -> dict:
    """Return the parsed template config."""
    return load_config("promql_templates.yaml")


def render_template(template_id: str) -> QuerySpec:
    """
    Render a template by id.

    Parameters
    ----------
    template_id : str
        Key under `templates`.

    Returns
    -------
    spec : QuerySpec
        Query ready to execute.

    Raises
    ------
    ToolInputError
        If the template id is unknown.
    """
    template_dict = templates_config()["templates"].get(template_id)
    if template_dict is None:
        raise ToolInputError(f"unknown PromQL template {template_id!r}")
    return QuerySpec(
        template_id=template_id,
        query_type=template_dict["type"],
        expr=" ".join(template_dict["expr"].split()),
        description=template_dict["description"],
        minutes=int(template_dict.get("minutes", 0)),
        step_seconds=int(template_dict.get("step_seconds", 0)),
    )


def alert_evidence_plan(alert_name: str, profile: str) -> dict:
    """
    Return the evidence plan for an alert: `{templates: [...], log_services: [...]}`.

    Parameters
    ----------
    alert_name : str
        Validated alert name.
    profile : str
        Deployment profile; the Pushgateway profile has its own plans.

    Returns
    -------
    plan_dict : dict
        Template ids and log services; empty lists for an unknown alert.
    """
    section = "pushgateway_alerts" if profile == "pushgateway" else "alerts"
    plan_dict = templates_config()[section].get(alert_name)
    if plan_dict is None:
        return {"templates": [], "log_services": []}
    return {
        "templates": list(plan_dict["templates"]),
        "log_services": list(plan_dict["log_services"]),
    }


def known_alert_names() -> frozenset[str]:
    """Alert names for which an evidence plan exists, across profiles."""
    config = templates_config()
    return frozenset(config["alerts"]) | frozenset(config["pushgateway_alerts"])


def template_exprs() -> frozenset[str]:
    """Normalized expressions of every template, for exact-match allowlisting."""
    return frozenset(
        " ".join(template_dict["expr"].split())
        for template_dict in templates_config()["templates"].values()
    )


# ============= Free-form expressions =============


def referenced_metric_names(expr: str) -> set[str]:
    """
    Extract identifiers that name metrics in a PromQL expression.

    Parameters
    ----------
    expr : str
        Expression.

    Returns
    -------
    metric_names : set[str]
        Identifiers outside label matchers, strings and durations that are not functions,
        aggregation operators or keywords.
    """
    stripped = STRING_PATTERN.sub(" ", expr)
    stripped = LABEL_MATCHER_PATTERN.sub(" ", stripped)
    stripped = DURATION_PATTERN.sub(" ", stripped)
    stripped = re.sub(
        r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)", " ", stripped
    )
    return {
        token
        for token in IDENTIFIER_PATTERN.findall(stripped)
        if token.lower() not in PROMQL_KEYWORDS and not token[0].isdigit()
    }


def validate_promql(expr: str) -> str:
    """
    Accept an expression that is an exact template or references only allowlisted metrics.

    Parameters
    ----------
    expr : str
        Expression, possibly LLM- or client-supplied.

    Returns
    -------
    expr : str
        The normalized expression.

    Raises
    ------
    ToolInputError
        If the expression is too long, empty, or names a metric outside the allowlist.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ToolInputError("promql must be a non-empty string")
    if len(expr) > MAX_PROMQL_CHARS:
        raise ToolInputError(f"promql exceeds the {MAX_PROMQL_CHARS} character limit")
    normalized = " ".join(expr.split())
    if normalized in template_exprs():
        return normalized
    patterns_list = [re.compile(pattern) for pattern in ALLOWLISTS_DICT["promql_metric_patterns"]]
    metric_names = referenced_metric_names(normalized)
    if not metric_names:
        raise ToolInputError("promql references no metric")
    rejected_list = sorted(
        name for name in metric_names if not any(p.match(name) for p in patterns_list)
    )
    if rejected_list:
        raise ToolInputError(f"promql references metrics outside the allowlist: {rejected_list}")
    return normalized
