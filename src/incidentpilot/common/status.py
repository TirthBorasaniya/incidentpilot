"""Incident lifecycle statuses, and how long an approval lasts, shared by the API, graph,
executor, harness and evaluation."""

from datetime import timedelta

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

# an unanswered approval expires after this time, and an approved action must start within it
APPROVAL_TTL = timedelta(minutes=15)
