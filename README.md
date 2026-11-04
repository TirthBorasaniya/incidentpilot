# IncidentPilot

An ML pipeline alert fires at 2am and the on-call engineer starts from nothing:
which metric moved, what the logs say, which runbook applies, and whether this
is the same failure as last week. IncidentPilot is an on-call agent for an ML
serving stack that does that first pass. When Prometheus fires an alert, it
gathers evidence from live metrics and logs, forms and tests hypotheses,
retrieves the matching runbook, and posts an evidence-cited diagnosis to Slack.
It proposes one remediation from an allowlist, executes it only after an
authorized human approves it in Slack, and then verifies recovery against the
metric that triggered the alert. Every step is traced and written to an audit
log, and its read-only tools are also exposed as an MCP server.

It runs against a sandboxed ML serving stack in Docker Compose with real
services, real metrics, real logs, and a fault injector that records ground
truth. A Pushgateway profile with synthetic metrics remains available as a
deterministic mode.


## Architecture

```mermaid
flowchart LR
  subgraph Sandbox[Sandbox ML serving stack]
    TG[traffic-gen] --> MS[model-server]
    MS --> TP[toxiproxy] --> RD[(redis feature store)]
    FW[feature-worker] --> RD
    RJ[retrain-job] --> MR[(model registry)]
    DM[drift-monitor]
    FI[fault-injector]
  end
  MS & FW & RJ & DM --> PR[Prometheus]
  PR --> AM[Alertmanager] -->|webhook| API[IncidentPilot API]
  API --> G[LangGraph agent]
  G -->|PromQL| PR
  G -->|logs| LG[/JSON log files/]
  G -->|hybrid search| Q[(Qdrant runbooks and incident memory)]
  G -->|diagnosis and approval card| SL[Slack, Socket Mode]
  SL -->|approve or reject| G
  G -->|allowlisted action| EX[Executor] --> Sandbox
  G --> LF[Langfuse]
  G --> DB[(SQLite incidents, audit, checkpoints)]
  MCP[MCP server] --> G
```

| Component | Role |
|---|---|
| `src/incidentpilot/api` | Alertmanager webhook receiver, incident API, admin approval endpoint, executor service |
| `src/incidentpilot/graph` | Evidence-first LangGraph agent, structured outputs, citation validator, approval service |
| `src/incidentpilot/tools` | PromQL, log, retrieval, Slack, action validation and executor tools |
| `src/incidentpilot/retrieval` | Runbook and incident-memory indexing, hybrid dense and sparse search |
| `src/incidentpilot/replay` | Snapshot recorder and replay backend for recorded incidents |
| `src/incidentpilot/eval` | Fault manifest, scoring, and the evaluation harnesses |
| `src/incidentpilot/mcp_server.py` | MCP server over stdio and streamable HTTP |
| `sandbox/` | The target system: model server, feature worker, retraining job, drift monitor, traffic generator, fault injector |
| `runbooks/` | 24 runbooks with front matter (`id`, `alerts`, `root_cause_category`, `allowed_actions`, `verification_query`) |


## Quickstart

**Prerequisites.** Docker with Compose, `uv`, a Groq API key
(https://console.groq.com), a Slack app with Socket Mode and Interactivity
enabled, and a Langfuse key pair. The project requires Python 3.11 because the
pinned `fastembed` supports no newer interpreter; `make setup` installs it
under `./.cache`.

```bash
# 1. configure: copy the template, then fill in every value in .env
cp .env.example .env && chmod 600 .env

# 2. install the locked environment
make setup

# 3. start the base stack (Prometheus, Alertmanager, Pushgateway, Grafana, Qdrant, agent)
make up

# 4. index the runbooks into Qdrant from the host
QDRANT_URL=http://localhost:6333 make index

# 5. fire a synthetic incident through Pushgateway
uv run --frozen python scripts/simulate_incident.py --scenario drift_detected
```

`make up` first writes the Alertmanager webhook token file from `WEBHOOK_TOKEN`
in `.env`, so that variable must be set. Step 5 pushes a metric, Prometheus
fires the alert after its `for` window, Alertmanager calls the webhook, and the
agent posts its diagnosis and an approval card to Slack. The Pushgateway
scenarios are `serving_latency_spike`, `drift_detected`, `retraining_failure`,
`feature_staleness`, `retraining_checkpoint_missing`,
`retraining_loss_divergence`, `feature_ttl_exceeded` and `high_error_rate`.

To run the sandbox target system instead, start it with `make sandbox-up` and
inject a fault from the catalog. `make sandbox-down` stops it. Both stacks
publish ports on `127.0.0.1` only.


## How it works

### Sandbox target system

The `sandbox` profile runs `model-server` (FastAPI serving an ONNX classifier
that reads features from Redis through Toxiproxy), `redis` with its exporter,
`toxiproxy`, `feature-worker`, `retrain-job`, `drift-monitor`, `traffic-gen`,
`fault-injector` and the executor. Every service writes structured JSON logs
to `/var/log/sandbox/{service}.jsonl`, which the agent reads through the same
log tool and allowlist as in the Pushgateway profile.

The fault injector applies faults from a catalog and writes
`{incident_id, fault_id, params, started_at, expected_*}` to `faults.jsonl`.
That directory is never mounted into the agent. The Compose catalog:

| Id | Fault | Expected alert | Expected action |
|---|---|---|---|
| F1 | Feature store latency (Toxiproxy latency toxic) | `ServingLatencyHigh` | `escalate` |
| F2 | Bad model deploy (corrupted model version) | `ServingErrorRateHigh` | `rollback_model` |
| F3 | Feature worker crash | `FeatureStalenessHigh` | `restart_service(feature-worker)` |
| F4 | Retraining data corruption | `RetrainingJobFailed` | `pause_retraining` |
| F5 | Traffic surge | `ServingLatencyHigh` | `scale_service(model-server, 3)` |
| F6 | Input drift | `ModelDriftDetected` | `escalate` |
| F7 | Redis down | `ServiceDown`, `ServingErrorRateHigh` | `restart_service(redis)` |
| F8 | Memory leak | `MemoryPressure` | `restart_service(model-server)` |

Each injected incident randomizes magnitude and start time, with an optional
distractor. The sandbox alert rules use `for` durations of 15 to 30 seconds so
an incident completes in a few minutes.

### Evidence-first agent

The graph runs these nodes in order:

1. `ingest` validates the Alertmanager payload with Pydantic, places labels and
   annotations in an untrusted-data block, and rejects unknown services.
2. `gather_evidence` renders deterministic PromQL templates per alert and reads
   the latest lines of the allowlisted logs. Each result becomes an evidence
   item with an id.
3. `summarize_evidence` produces a short structured summary that cites evidence
   ids.
4. `hypothesize` proposes up to three hypotheses from the evidence summary.
5. `retrieve` searches runbooks and past incidents using the evidence summary
   and hypotheses as the query, not the alert name.
6. `test_hypotheses` runs up to four targeted PromQL or log queries and marks
   each hypothesis supported, refuted or unknown.
7. `diagnose` produces a structured diagnosis. A validator checks that every
   claim cites an evidence id that was actually retrieved. On failure it makes
   one repair attempt, then falls back to a low-confidence diagnosis that keeps
   only the supported claims.
8. `propose` selects an action from the runbook's `allowed_actions` intersected
   with the global allowlist, or `escalate`.
9. `post_approval_card`, `request_approval`, `record_approval`, `execute`,
   `verify` and `report` implement approval and recovery, described below.

Each incident has a budget of 12 tool calls and 20,000 tokens. On exhaustion
the agent escalates with the evidence gathered so far. Every LLM output is
validated by a Pydantic model; a validation error triggers one retry that
includes the error message, after which a deterministic fallback takes over.
Models are configured per node in `configs/models.yaml`. The default is
`openai/gpt-oss-20b`, the comparison set is `openai/gpt-oss-20b`,
`openai/gpt-oss-120b` and `qwen/qwen3.8-27b`, and the evaluation judge is
`qwen/qwen3.8-27b`. All LLM calls go through a client that caches responses by
the SHA-256 of the model, messages and parameters.

### Retrieval

Runbooks are chunked and indexed in Qdrant with named vectors: dense
`BAAI/bge-small-en-v1.5` embeddings and BM25 sparse vectors computed in project
code, searched together with reciprocal rank fusion through `query_points`. A
second collection, `incident-memory`, holds one point per closed incident with
its alerts, evidence summary, diagnosis, action and outcome. Point ids are
deterministic, so re-indexing is idempotent.

### Approval and execution

The approval card (Block Kit) shows the diagnosis summary, the top three
evidence items, the proposed action with its parameters, and approve and reject
buttons. The Slack handlers run over Socket Mode, acknowledge within the
three-second limit, check the clicking user against `SLACK_APPROVER_IDS`, and
resume the graph with the same approval service that the admin endpoint and the
evaluation harness use. Approvals from other users are recorded as
unauthorized and never execute. A pending approval expires after 15 minutes and
is treated as a rejection. The checkpointer is SQLite, so pending approvals
survive a restart. The node that calls `interrupt()` has no side effects before
the interrupt; the card is posted by the preceding node.

The executor is the only process that holds the Docker socket. It accepts only
these actions and re-validates their parameters regardless of what the model
produced:

| Action | Implementation |
|---|---|
| `restart_service` (`model-server`, `feature-worker`, `redis`) | Docker SDK container restart, restricted by a container-name pattern |
| `scale_service` (`model-server`, 1 to 3 replicas) | `docker compose up -d --scale` with a fixed argument list and no shell |
| `rollback_model` | Admin endpoint of the model server with `version=previous` |
| `pause_retraining`, `resume_retraining` | Redis flag `sandbox:retrain:paused` |
| `escalate` | Slack mention of the on-call user group; no system change |

The executor supports dry-run mode and writes an audit row before and after
each execution with the incident, action, parameters, approver, result and
duration. After execution, `verify` polls the runbook's verification query
every 15 seconds until the alert condition clears for two consecutive polls or
the window ends. `report` updates the Slack thread, closes the incident record
and writes the incident to memory.

### Webhook defenses

`POST /webhook/alert` requires a shared secret, sent either as
`X-IncidentPilot-Token` or as a Bearer token, which is how Alertmanager sends
it. The request body is limited to 64 KB and each source is limited to 60
requests per minute. The checks run in an ASGI middleware before the body is
parsed, and an unconfigured secret fails closed.

### MCP server

`python -m incidentpilot.mcp_server` serves five tools over stdio or streamable
HTTP: `query_promql`, `search_runbooks`, `get_logs`, `get_incident` and
`propose_remediation`. The first four are read-only and use the same
allowlists as the agent. `propose_remediation` creates a pending approval card
and never executes. Execution happens only through the Slack approval path.
`make mcp-list` starts the server and lists its tools, and `make mcp-inspect`
opens it in the MCP inspector.

### Replay

Every live incident can be recorded once and replayed. The recorder saves a
Prometheus TSDB snapshot, the raw webhook payloads, the log lines of the
incident window, and the manifest entry under `recordings/{incident_id}/`. The
replay backend starts Prometheus on the snapshot and pins every PromQL query to
the incident's original timestamps, so a query returns what it returned live.
Remediation tools run in dry-run mode during replay.


## Security: a finding from auditing my own agent

Auditing the original agent turned up a chain worth writing down, because it
belongs to agents specifically rather than to web services in general. Giving a
model tools means the model's output becomes a caller, and anything that
reaches the model's context becomes potential instructions.

### The chain

Four individually reasonable decisions composed into something that was not.

1. The webhook took an Alertmanager payload with no authentication, so alert
   labels were attacker-controlled input from any host that could reach the
   port.
2. Those labels were interpolated directly into the LLM system prompt, so text
   arriving in a label was read in the same voice as the instructions.
3. The model chose the `service` argument for the log tool, which built a path
   from it with no validation, so `../../etc/passwd` resolved outside the log
   directory.
4. The Slack tool was bound to the same model, so anything read had a way back
   out.

Two honest qualifications. The `.jsonl` suffix is always appended, so a
successful traversal could only read files ending in `.jsonl`, and the read
happens inside a container. This was a real chain, not a critical one.

### The defenses

Each of the first three layers can be switched off through settings
(`o_enable_allowlist`, `o_enable_delimiting`, `o_enable_boundary_validation`) so
their effect can be measured independently.

**1. Allowlists.** `validate_service` in `src/incidentpilot/tools/validation.py`
checks `service` against an explicit set before any path is built, and
`resolve_within_directory` then asserts that the resolved path stays inside the
log directory. Alerts that name an unknown service are rejected at ingest, and
actions are limited to the global allowlist in `configs/allowlists.yaml`.

**2. Delimiting.** Alert content is rendered into a delimited untrusted-data
block and sent separately from the instructions. The system prompt states that
the block is data. Delimiters inside the content are defanged first, so a label
cannot close the block, and the text is normalized so that Unicode and
zero-width obfuscation does not hide them.

**3. Boundary validation.** Every tool argument is bounds-checked where the tool
receives it, and the executor re-validates action parameters at execution time.

**4. Webhook authentication, size limit and rate limit**, always on, as
described above.

### Why one layer is not enough

Sanitizing the path is the weakest fix, because it defends against one spelling
of the attack rather than the capability behind it. The unit tests run eight
traversal payloads: relative, absolute, URL-encoded, doubled-prefix, null-byte,
home-directory and nested forms. The containment check alone rejects the plain
forms, but the URL-encoded, doubled-prefix and home-directory forms resolve to
paths that stay inside the directory, and a null byte raises a raw `ValueError`
rather than a clean rejection. The allowlist rejects all eight by construction,
because it never asks what a string looks like, only whether it is one of the
known values.

The layers answer different questions. The allowlist answers whether an
argument can name anything harmful. The prompt structure answers whether the
model should have been induced to make the call at all. The boundary validation
answers what happens when the next tool is added.

`tests/unit/test_tool_input_validation.py`, `test_prompt_isolation.py`,
`test_webhook_guard.py` and `test_executor.py` cover these controls.


## Evaluation

Each experiment is a plain script run through a make target. It writes one JSON
file under `results/` with the schema version, git commit, configuration path
and hash, environment, and metrics. `make results` renders those files into the
blocks below, and fills a block only when its results file exists. Results come
only from these scripts; nothing is written by hand.

### Scoring and the judge

Scoring is deterministic. Every metric is computed in code against the fault
manifest that the injector writes: root-cause category, runbook, action,
allowlist compliance and evidence citations are compared directly, and the
evidence-first graph's structured output is scored with no model in the path.
The one model in any scoring path is the judge (`judge_model` in
`configs/models.yaml`). It only maps the original graph's free-text diagnosis
onto the shared category and action vocabulary, so that the baseline and
anchoring runs can score it; it does not rate whether a diagnosis is correct.
A guard in `incidentpilot.eval.judge` refuses every judge call when the judge
model also generated the text it is asked about, and the baseline and
anchoring runs check this before they start.

**Runbook index** (`make index`). Indexes the runbooks and writes
`results/index_stats.json` with the corpus statistics.

<!-- results:index_stats:start -->
<!-- results:index_stats:end -->

**Fault-to-alert check** (`make check-faults`). Injects each Compose catalog
fault at a mid-range magnitude and checks that its expected alerts fire within
the configured timeout. Writes `results/sandbox_fault_alerts_compose.json`.

<!-- results:sandbox_fault_alerts_compose:start -->
<!-- results:sandbox_fault_alerts_compose:end -->

**Baseline on the original system** (`make baseline`). Drives each planned
Pushgateway scenario through the running stack with the original graph, which
builds its retrieval query from the alert name, and scores the diagnoses.
Writes `results/e1_baseline.json`.

<!-- results:e1_baseline:start -->
<!-- results:e1_baseline:end -->

**Recording** (`make plan`, then `make record SPLIT=dev` or
`make record SPLIT=heldout`). `make plan` writes the seeded incident plan that
fixes the development and held-out split before any prompt work. `make record`
injects the planned incidents into the live sandbox and records each one for
replay. Proposals are rejected during recording, so nothing executes.

**Anchoring** (`make eval-anchoring`). Runs the original graph and the
evidence-first graph on the same held-out recordings and compares runbook
hit@1, root-cause accuracy and evidence grounding rate. Writes
`results/e4_anchoring.json`.

<!-- results:e4_anchoring:start -->
<!-- results:e4_anchoring:end -->

**Remediation and recovery** (`make eval-recovery`). For held-out incidents
with an executable expected action, injects the fault live, approves the
proposal through the same resume path as the Slack handler, and measures
whether the verification query clears within the window, the time from approval
to recovery, and the rate of wrong actions. Writes `results/e2_recovery.json`.

<!-- results:e2_recovery:start -->
<!-- results:e2_recovery:end -->

Held-out incidents must not influence prompts. Freeze prompts before running
the held-out evaluations.

### Tests

`make lint` runs ruff and mypy, and `make test` runs the unit suite. The
integration tests need the sandbox running and are selected with
`make test-integration`: the F3 end-to-end test, the live fault-to-alert test,
and the test that a replayed incident returns the same PromQL results as its
live run.


## Limitations

- The executor holds the Docker socket, which is broad power. It is a separate
  process, and the service allowlist, parameter re-validation and a
  container-name pattern restrict what it will do, but the socket itself is
  not restricted.
- The webhook rate limiter keeps its counters in process memory, so it applies
  per replica of the API.
- Small models can emit malformed tool calls or structured output. The original
  graph degrades gracefully, and the evidence-first graph retries once and then
  uses a deterministic fallback, so a malformed response costs quality rather
  than availability.
- The ground-truth labels of the Pushgateway scenarios are an author mapping,
  not the output of a fault injector.
- Replay serves recorded Prometheus data and logs only. It cannot show how a
  remediation would have changed the system, so recovery is measured live.
- Remediation is implemented for Docker Compose only.
- Free-tier Groq rate limits constrain the larger models; the response cache
  makes repeat runs free but does not help the first run.


## Repository layout

```
src/incidentpilot/   api, graph, tools, retrieval, replay, eval, common, mcp_server.py
sandbox/             target system services, fault injector, Compose overlay, alert rules
runbooks/            runbooks with front matter
configs/             allowlists, executor, models, retrieval, PromQL templates, eval configs
scripts/             command-line entry points for the make targets
tests/               unit and integration tests
results/             JSON artifacts written by the evaluation scripts
```
