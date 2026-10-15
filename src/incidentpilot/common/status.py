"""Incident lifecycle statuses shared by the API, graph, harness and evaluation."""

OPEN = "open"
INVESTIGATING = "investigating"
AWAITING_APPROVAL = "awaiting_approval"
EXECUTING = "executing"
VERIFYING = "verifying"
RESOLVED = "resolved"
UNRESOLVED = "unresolved"
ESCALATED = "escalated"
REJECTED = "rejected"
EXPIRED = "expired"
FAILED = "failed"
DIAGNOSED = "diagnosed"

CLOSED_STATUSES = frozenset({RESOLVED, UNRESOLVED, ESCALATED, REJECTED, EXPIRED, FAILED, DIAGNOSED})
SETTLED_STATUSES = CLOSED_STATUSES | {AWAITING_APPROVAL}
