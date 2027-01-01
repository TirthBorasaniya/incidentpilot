# Architecture

IncidentPilot has four parts: a target system to protect, the agent that diagnoses and repairs
it, the evaluation machinery that measures the agent, and the surfaces through which people
and other tools reach it.

## The target system

The sandbox is a small ML serving stack with real services, real metrics and real logs, in Docker
Compose.

| | |
|---|---|
| Services | containers in the `sandbox` profile |
| Metrics | Prometheus with static and DNS targets |
| Alert rules | `sandbox/prometheus/alert_rules.yml` |
| Logs | JSON lines in files |
| Remediation | Docker SDK, `docker compose --scale`, Redis flag |
| Faults | F1 to F8 |
| Authority | the executor and the fault injector hold the Docker socket, the agent does not |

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
  deterministic fallback. A diagnosis drops or repairs claims that cite evidence the incident
  did not retrieve.
- A budget of 12 tool calls and 20,000 tokens per incident ends in escalation with the evidence
  gathered so far.

### Correlation

`configs/topology.yaml` declares the service dependency graph, a group window, a hop limit and a
dispatch hold. An alert joins an open incident if it arrives within the window of that incident's
first alert and its service is within the hop limit of the incident's services. The decision is
plain code. The agent for a new incident starts after the hold and re-reads its group from the
webhook log, so alerts that arrived meanwhile are investigated together.

## Run inspector

`src/incidentpilot/inspector` reads a recorded run of any agent and writes one page that shows
where each statement of the answer comes from. A reader turns the recording into numbered steps
and says what each can show: a result of this run, a general text, the question, a failed call,
an empty result. The lookup compares numbers, ids, dates, times and runs of four words, and only
with earlier steps. The package imports nothing from the agent.

For an incident of this agent, the reader takes the incident record and its stored model calls. An
evidence item stands before the first call whose prompt has it, and holds the summary that the
model was given. The agent's statements name evidence ids, so each citation gets a label of its
own: whether that evidence has the words or the number, or whether its query had failed.

## Trust boundaries

| Boundary | Control |
|---|---|
| Webhook to API | shared secret, 64 KB body limit, per-source rate limit |
| Alert content to the model | delimited untrusted-data block, delimiters defanged, instruction-like text neutralized |
| Model output to tools | allowlists on services and actions, re-validation at the tool boundary |
| Agent to the system | proposals only; execution through Slack approval, in a separate process; the agent itself holds no authority to change the system |
| Recording to the inspector's page | escaped text, hidden characters shown by their code, a content security policy that allows one style and one script by hash |
| Agent to the fault manifest | none: the manifest lives where the agent has no mount, and the injector token is blanked for its container |

## Evaluation

Recorded-evidence replay makes model comparisons fair. When a live incident closes, the recorder
saves a Prometheus snapshot, the raw webhooks with arrival times, the log window and the manifest
entry. The replay backend starts Prometheus on the snapshot and pins every query to the original
timestamps, so a model's queries return what they returned live.

| Evaluation | What it measures | Make target |
|---|---|---|
| Recorded incidents | how often the diagnosis matches the injected fault in ten live incidents | `make record` |
| Benchmark | diagnosis, runbook and action accuracy, grounding, grouping, cost and latency per model | `make benchmark` |
| Recovery | recovery after an approved remediation, measured live | `make eval-recovery` |
| Security | attack success per defense configuration | `make redteam` |

Scoring is deterministic against the fault manifest. No model takes part in any score.
