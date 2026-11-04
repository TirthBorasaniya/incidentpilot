# Architecture

IncidentPilot has four parts: a target system to protect, the agent that diagnoses and repairs
it, the evaluation machinery that measures the agent, and the surfaces through which people
and other tools reach it.

## The target system

The sandbox is a small ML serving stack with real services, real metrics and real logs. It runs
in two forms that expose the same services, metrics, alert names and fault catalog.

| | Docker Compose | Kubernetes (kind) |
|---|---|---|
| Services | containers in the `sandbox` profile | Deployments in namespace `sandbox`; retraining is a CronJob |
| Metrics | Prometheus with static and DNS targets | kube-prometheus-stack with ServiceMonitors |
| Alert rules | `sandbox/prometheus/alert_rules.yml` | the same rules in `sandbox/k8s/prometheus-rules.yaml`, plus `PodCrashLooping`, `PodOOMKilled`, `DeploymentReplicasMismatch` |
| Logs | JSON lines in files | JSON lines on stdout, read with `read_namespaced_pod_log` |
| Remediation | Docker SDK, `docker compose --scale`, Redis flag | patches of Deployments, their scale subresource and the CronJob |
| Faults | F1 to F8 | F1 to F10 |
| Authority | the executor holds the Docker socket | the executor runs under a namespace-scoped service account |

The fault injector applies one catalog fault at a time and writes its ground truth, including
the expected alerts, root cause category, runbook and action, to a manifest the agent cannot
read.

## The agent

```mermaid
flowchart TD
  W[Alertmanager webhook] --> C{correlate}
  C -->|joins an open incident| J[attach the alert]
  C -->|new incident| H[hold, then read the group]
  H --> I[ingest]
  I --> E[gather_evidence]
  E --> S[summarize_evidence]
  S --> Y[hypothesize]
  Y --> R[retrieve]
  R --> T[test_hypotheses]
  T --> D[diagnose]
  D --> P[propose]
  P -->|escalate| REP[report]
  P -->|state-changing| A[post_approval_card]
  A --> Q[request_approval]
  Q --> V[record_approval]
  V -->|approve by an authorized user| X[execute]
  V -->|otherwise| REP
  X --> F[verify]
  F --> REP
  REP --> PM[postmortem]
```

The graph is evidence first. Deterministic PromQL templates and log reads produce numbered
evidence items before any model runs, and every later claim must cite those ids. The alert name
selects which evidence to gather, but it is never the retrieval query.

Safety properties, each enforced in code and tested:

- The node that calls `interrupt()` has no side effects before the interrupt, because LangGraph
  re-runs an interrupted node from its start. The card is posted by the node before it.
- `execute` runs only when the decision is `approve` and the approver is authorized, and the
  executor re-validates the action and its parameters against the allowlist whatever the model
  produced. Non-allowlisted actions never execute.
- Every LLM output is validated by a Pydantic model, with one repair attempt and then a
  deterministic fallback. Diagnoses and postmortem narratives drop or repair claims that cite
  evidence the incident did not retrieve.
- A budget of 12 tool calls and 20,000 tokens per incident ends in escalation with the evidence
  gathered so far.

### Correlation

`configs/topology.yaml` declares the service dependency graph, a group window, a hop limit and a
dispatch hold. An alert joins an open incident if it arrives within the window of that incident's
first alert and its service is within the hop limit of the incident's services. The decision is
plain code. The agent for a new incident starts after the hold and re-reads its group from the
webhook log, so alerts that arrived meanwhile are investigated together.

### Postmortems

When an incident closes, `report` writes `postmortems/{incident_id}.md`. The timeline is built from
the audit log, the impact from the alert times and PromQL peaks, and the evidence appendix from
the evidence items; only the narrative sections come from a model, and each narrative claim is
dropped unless it cites a retrieved evidence id.

## Trust boundaries

| Boundary | Control |
|---|---|
| Webhook to API | shared secret, 64 KB body limit, per-source rate limit |
| Alert content to the model | delimited untrusted-data block, delimiters defanged, instruction-like text neutralized |
| Model output to tools | allowlists on services and actions, re-validation at the tool boundary |
| Agent to the system | proposals only; execution through Slack approval, in a separate process that alone holds the authority to change the system |
| Agent to the fault manifest | none: the manifest lives where the agent has no mount, and the agent holds no injector token |

## Evaluation

Recorded-evidence replay makes model comparisons fair. When a live incident closes, the recorder
saves a Prometheus snapshot, the raw webhooks with arrival times, the log window and the manifest
entry. The replay backend starts Prometheus on the snapshot and pins every query to the original
timestamps, so a model's queries return what they returned live.

| Evaluation | What it measures | Make target |
|---|---|---|
| Baseline | the original graph on the Pushgateway profile | `make baseline` |
| Benchmark | diagnosis, runbook and action accuracy, grounding, grouping, cost and latency per model | `make benchmark` |
| Anchoring | the original graph against the evidence-first graph | `make eval-anchoring` |
| Recovery | recovery after an approved remediation, measured live | `make eval-recovery`, `make k8s-eval-recovery` |
| Security | attack success per defense configuration | `make redteam` |
| Postmortems | timeline correctness, citation share, root-cause rating | `make eval-postmortems` |

Scoring is deterministic against the fault manifest. A judge model appears only where free text
must be mapped to the shared vocabulary or a root cause must be rated, and a guard refuses any
judge call on output that the judge model generated.
