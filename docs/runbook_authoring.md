# Writing a runbook

A runbook is a markdown file in `runbooks/` with YAML front matter. The agent retrieves it by
meaning, reads its diagnostic steps, chooses one of its allowed actions, and verifies recovery
with its query. Both the front matter and the body are checked by `tests/unit/test_runbooks.py`.

## File name and identity

Name the file `NN_short_name.md`. The runbook id is the `id` in the front matter, and falls back
to the file name without its number and with hyphens, so `24_deployment_replicas_mismatch.md`
is `deployment-replicas-mismatch`. The fault catalog in `configs/eval/faults.yaml` refers to
runbooks by id.

## Front matter

```yaml
---
id: model-rollback
alerts: [ServingErrorRateHigh]
root_cause_category: bad_deploy
allowed_actions:
  - action: rollback_model
  - action: escalate
verification_query: 'sum by (service) (rate(sandbox_requests_total{status="error"}[1m])) / sum by (service) (rate(sandbox_requests_total[1m])) > 0.05'
---
```

| Field | Rule |
|---|---|
| `id` | Unique, lowercase, hyphenated. |
| `alerts` | One or more alert names this runbook handles. The alert must have an evidence plan under `alerts` in `configs/promql_templates.yaml`. |
| `root_cause_category` | One of the categories listed in `configs/eval/faults.yaml` under `root_cause_categories`. |
| `allowed_actions` | The actions the agent may propose for this runbook, each as `action` and optional `params`. The last entry must be `escalate`. |
| `verification_query` | A PromQL expression that returns a result while the alert condition holds and nothing once it has cleared. It must pass the PromQL allowlist: only the metric names in `configs/allowlists.yaml` under `promql_metric_patterns` may appear. |

The agent intersects `allowed_actions` with the global allowlist in `configs/allowlists.yaml`, and
the executor re-validates the parameters again at execution time, so a runbook can narrow but
never widen what the agent may do. Parameters that the allowlist bounds, for example
`scale_service` replicas from 1 to 3, are checked against those bounds. An action with fixed
parameters, such as `restart_service` with `service: feature-worker`, offers exactly that choice.

Use `escalate` alone when the evidence should go to a human and no state-changing action is
safe, as the feature store latency and input drift runbooks do.

## Body

Use these sections in this order, because retrieval chunks the body and the agent reads the
sections by their headings:

1. `# Title`
2. `## Symptoms`: what the alert and the metrics look like, with the alert name.
3. `## Common Causes`
4. `## Diagnostic Steps`: numbered, each with a concrete PromQL expression or log event the agent
   can check, and what the result means. Name the metric, not only the idea.
5. `## Recommended Actions`: each allowed action with the evidence that justifies it.
6. `## Contraindications`: actions that look right and are wrong here, and why. The agent treats
   a listed contraindication as a reason to escalate. The model that chooses the action always
   gets this section in full, and is told when a runbook has none.
7. `## Verification`: the condition that shows recovery, in words that match the query.
8. `## Related Alerts`

Write in plain, formal English. No em dashes, no emojis, no filler. Put concrete values in the
text where they exist, because the agent quotes them. Keep the body under 3,000 characters: in a
longer one, the longest sections lose their last items before the model chooses an action.

## Retrieval

Runbook bodies are split into chunks of 500 characters with 50 characters of overlap and indexed
with a dense embedding and a BM25 vector, then searched with both. The front matter is not
indexed. Run `make index` after any change to rebuild the collection; point ids are
deterministic, so reindexing is idempotent. Write symptoms in the words the logs and metrics use,
since the retrieval query is built from the evidence summary and the hypotheses, not from the
alert name.

## Adding an alert, a fault or an action

- A new alert needs an evidence plan in `configs/promql_templates.yaml` (templates in priority
  order and the services whose logs are read), a rule in `sandbox/prometheus/alert_rules.yml`,
  and a runbook that lists it.
- A new fault needs a catalog entry with its expected alert, category, runbook, action and
  magnitude, and an implementation in the fault backend.
- A new action needs an entry in the allowlist with its parameter domains, an implementation in
  the executor backend, a description for the approval card, and tests for the re-validation.

## Checks

`make test` runs the runbook tests: complete front matter, a known category, allowlisted actions
ending in `escalate`, a valid verification query, known section headings, one runbook per catalog
fault whose allowed actions include the expected one, and no em dashes.
