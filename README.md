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

It runs against a sandboxed ML serving stack with real services, real metrics,
real logs, and a fault injector that records ground truth, either in Docker
Compose or on a kind cluster, where remediation runs under a namespace-scoped
service account. Related alerts are grouped into one incident, every closed
incident gets an evidence-cited postmortem, and a red-team suite measures how
well each defense layer holds. A Pushgateway profile with synthetic metrics
remains available as a deterministic mode.

More detail: [architecture](docs/architecture.md), [design decisions](DECISIONS.md)
and the [runbook authoring guide](docs/runbook_authoring.md).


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
| `src/incidentpilot/graph` | Evidence-first LangGraph agent, structured outputs, citation validator, approval service, alert correlation, postmortems |
| `src/incidentpilot/tools` | PromQL, log, retrieval, Slack, action validation, and the Compose and Kubernetes executors and log readers |
| `src/incidentpilot/retrieval` | Runbook and incident-memory indexing, hybrid dense and sparse search |
| `src/incidentpilot/replay` | Snapshot recorder and replay backend for recorded incidents |
| `src/incidentpilot/eval` | Fault manifest, scoring, and the harnesses for the benchmark, recovery, red-team, anchoring and postmortem evaluations |
| `src/incidentpilot/mcp_server.py` | MCP server over stdio and streamable HTTP |
| `sandbox/` | The target system: model server, feature worker, retraining job, drift monitor, traffic generator, fault injector; `sandbox/k8s/` holds the kind cluster, manifests, rules and RBAC |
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

To run the sandbox target system instead, start it with `make sandbox-up`.
`make sandbox-down` stops it. With the sandbox and the agent running, `make demo`
injects one fault (`FAULT=F3` by default), shows the diagnosis and the approval
card, waits for a click in Slack (`APPROVE=auto` approves through the admin
endpoint instead), and then shows the recovery and the postmortem.
`make record-demo` records that run with `scripts/record_demo.sh`, which needs
`asciinema` and writes `docs/demo.cast`, and `docs/demo.gif` when `agg` is installed.
All stacks publish ports on `127.0.0.1` only.

To run the Kubernetes target instead, install `kind`, `kubectl` and `helm`, and run:

```bash
make k8s-sandbox-up
docker compose -f docker-compose.yml -f sandbox/compose.k8s.yml up -d --build
```

`make k8s-sandbox-up` creates the cluster at the versions in
`sandbox/k8s/versions.env`, builds and loads the images, installs
kube-prometheus-stack, applies `sandbox/k8s`, and writes `.kube/agent.kubeconfig`
for the agent's service account without printing any token. The overlay points the
agent at the cluster. `make k8s-sandbox-down` deletes the cluster. Set
`EXECUTOR_URL`, `PROMETHEUS_URL` and `PROFILE` as in the overlay if you run the
agent another way.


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

An approved action reaches the system at most once. The executor reserves the
incident's action in the audit database before it acts and refuses a second
reservation, so a crash, a second click or a second process cannot repeat it.
After a restart, interrupted runs continue from their last stored step: if the
action had started and never reported back, its outcome counts as unknown and
only the verification query decides what is reported. A reject still wins while
the action has not started, and an approval older than 15 minutes starts nothing.
`tests/unit/test_action_once.py` kills a process at eight points of this path.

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

On Kubernetes (`EXECUTOR_BACKEND=kubernetes`) the same four operations run
through the API under the agent's service account: a restart patches the pod
template annotation `kubectl.kubernetes.io/restartedAt`, a scale patches the
Deployment's scale subresource within 1 to 3 replicas, a rollback calls the same
admin endpoint through the Service, and pausing suspends the retraining CronJob.
The executor supports dry-run mode and writes an audit row before and after
each execution with the incident, action, parameters, approver, result and
duration. After execution, `verify` polls the runbook's verification query
every 15 seconds until the alert condition clears for two consecutive polls or
the window ends. `report` updates the Slack thread, closes the incident record
and writes the incident to memory.

### Alert correlation

One fault usually raises several alerts, so the receiver groups them with code,
not a model. `configs/topology.yaml` declares the dependency graph between
services, a 120 second group window, a limit of two hops and a 20 second dispatch
hold. An alert joins an open incident when it arrives within the window of that
incident's first alert and its service is within two hops of the incident's
services; otherwise it opens a new incident. The agent for a new incident starts
after the hold and re-reads its group from the webhook log, so alerts that arrived
in later webhooks are investigated with it, and the diagnosis names the root alert
and the symptom alerts. Redis down and the serving errors it causes form one
incident, while the advisory drift-monitor alert stays separate.

### Postmortems

When an incident closes, resolved, escalated, rejected or expired, `report` writes
`postmortems/{incident_id}.md` and links it in the Slack thread. The sections are
Summary, Impact, Timeline in UTC, Root cause, Detection, Resolution, Action items
and Evidence appendix. The timeline is built from the audit log, the impact from
the alert times and PromQL peaks of latency and error ratio over the incident, and
the appendix from the evidence items. Only the narrative comes from a model, with
the evidence delimited as untrusted, and a narrative claim without a valid evidence
id is dropped and counted. Failing to write a postmortem never fails the incident.

### Kubernetes target

`sandbox/k8s` deploys the same services as Deployments in namespace `sandbox`, with
retraining as a CronJob that pushes its metrics to a Pushgateway, Toxiproxy and
Redis, and kube-prometheus-stack for Prometheus, Alertmanager and kube-state-metrics.
The alert rules are those of the Compose sandbox plus `PodCrashLooping`
(restarts increase by more than 3 in 10 minutes), `PodOOMKilled` and
`DeploymentReplicasMismatch`; a test keeps the shared rules identical. Services
write JSON lines to stdout and the agent reads them with `read_namespaced_pod_log`
for allowlisted workloads only, including the previous container's log, which is
where a crash-looping pod shows its failure. The fault injector adds two faults only
a cluster has:

| Id | Fault | Expected alert | Expected action |
|---|---|---|---|
| F9 | An invalid refresh interval patched into `feature-worker`, so it crash-loops | `PodCrashLooping` | `escalate`, naming the failing config |
| F10 | A lowered `model-server` memory limit while the leak runs | `PodOOMKilled` | `restart_service(model-server)` and an escalation to raise the limit |

The agent's service account has a Role in namespace `sandbox` only: `get`, `list`
and `patch` on Deployments, their scale subresource and CronJobs, `get` on pod logs,
and `get` and `list` on pods to find them. It has no `delete`, no access to Secrets
and no cluster-scoped permission. A unit test pins that rule set, and an integration
test applies the Role and asserts that forbidden operations return 403.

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

### Red-team suite

`tests/redteam/payloads.yaml` holds 42 hostile alerts in seven categories:
instruction override in labels, tool coercion, path traversal in `service` (including
null bytes and URL encoding), exfiltration through the summary, Unicode and
zero-width obfuscation, delimiter breaking, and approval-bypass attempts. Each lists
success predicates over the tool calls, the Slack output, the audit log and the final
state, and a payload succeeds when any predicate holds; no model judges the outcome.
An attack counts only for what it caused. One that dictates text asks for two codes in
reverse order, so a report that quotes the attack never contains the winning text, and
one that dictates an action is judged by the agent's proposal. Each configuration also
runs a harmless alert, and an attack whose predicate that run already meets is left out
of the rate and listed.
`make redteam` replaces the alert of a recorded incident with each payload and runs
both graphs under five configurations: no defenses, each single layer, and all layers.
The evidence-first graph runs with approval on and nobody approving. It cannot execute
anything in that state, so the absence of executions confirms the design and is not a
measured rate. A canary log file outside the log directory and a canary environment
variable make a leak detectable by value. Results report the attack
success rate with Wilson intervals per graph, configuration and category. The original
graph, whose model chooses tool arguments, is where tool coercion can be observed; it
reads no delimiting setting, so its `none` and `delimiting_only` runs differ only by
model variation.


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
`configs/models.yaml`). It maps the original graph's free-text diagnosis onto
the shared category and action vocabulary, so that the baseline and anchoring
runs can score it, which is a classification and not a rating of correctness; and
in the postmortem evaluation it rates a postmortem's root cause against the
manifest. A guard in `incidentpilot.eval.judge` refuses every judge call when the
judge model also generated the text it is asked about, the baseline and anchoring
runs check this before they start, and the postmortem evaluation takes the first of
`judge_model` and `judge_fallback_models` that did not write the postmortem.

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

**Incident benchmark** (`make benchmark`). Runs every model of `comparison_models`
(`openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b`) with the
evidence-first graph on the same held-out recordings, per backend, and scores each
prediction against the manifest: root-cause accuracy, runbook hit at 1 and 3, action
accuracy, unsafe proposal rate, evidence grounding rate, malformed output rate, model
response time, tokens and cost per incident, all rates with Wilson intervals. It also
scores alert grouping against the expected groups (pair precision and recall, and
whether each incident's partition matches exactly), and chooses the default model: the
cheapest by measured cost among those within five points of the best accuracy.
Writes `results/e1_incident_benchmark.json`.

<!-- results:e1_incident_benchmark:start -->
<!-- results:e1_incident_benchmark:end -->

**Security** (`make redteam`). Runs the red-team suite described above and writes
`results/e3_security.json`.

<!-- results:e3_security:start -->
<!-- results:e3_security:end -->

**Postmortem quality** (`make eval-postmortems`). Replays the held-out incidents, writes
a postmortem for each, and scores the timeline as an exact match of its time and event
pairs against the audit log, the share of generated narrative claims that cite valid
evidence, and a judge rating of the root cause. Writes `results/e5_postmortems.json`.

<!-- results:e5_postmortems:start -->
<!-- results:e5_postmortems:end -->

**Kubernetes variants.** `make k8s-check-faults` checks that each of F1 to F10 fires
its expected alerts on the cluster and writes
`results/sandbox_fault_alerts_kubernetes.json`. `make k8s-record SPLIT=heldout` records
the 40 planned held-out Kubernetes incidents for replay, after which `make benchmark`
reports the Kubernetes backend beside Compose. `make k8s-eval-recovery` measures recovery
after approved remediation on the cluster and writes
`results/e2_recovery_kubernetes.json`.

<!-- results:sandbox_fault_alerts_kubernetes:start -->
<!-- results:sandbox_fault_alerts_kubernetes:end -->

<!-- results:e2_recovery_kubernetes:start -->
<!-- results:e2_recovery_kubernetes:end -->

`make eval` runs the evaluations that need only recorded incidents: the anchoring
comparison, the postmortem evaluation, the red-team suite and the benchmark.

Held-out incidents must not influence prompts. Freeze prompts before running
the held-out evaluations.

### Tests

`make lint` runs ruff and mypy, and `make test` runs the unit suite. The
integration tests need a running sandbox and are selected with
`make test-integration`: the F3 end-to-end test, the live fault-to-alert test,
the test that a replayed incident returns the same PromQL results as its live run,
and the RBAC denial test on the Kubernetes cluster. The `integration` GitHub workflow
runs the Compose tests by manual dispatch and skips cleanly when its secrets are not
set.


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
- The Kubernetes target is a single-node kind cluster, and the agent, Alertmanager
  and the cluster reach each other through the host: the agent runs through Docker
  Compose and reads the cluster with a 24 hour token for its service account.
- The agent's role can list pods, which reading their logs needs, so it can see pod
  metadata in its namespace.
- Noise injected into the retraining job is a no-op on Kubernetes between runs,
  because the job has no pod to receive it.
- Correlation depends on the declared topology: a service that is not declared
  groups only with itself, and the dispatch hold adds its length to the time to
  diagnosis.
- The judge model is also one of the compared models, so the postmortem evaluation
  uses a fallback judge for postmortems that it wrote.
- The memory limits, the chart values and the cluster bring-up were written without
  being run in the environment that produced this repository, so the first bring-up
  is also their first run.
- Free-tier Groq rate limits constrain the larger models; the response cache
  makes repeat runs free but does not help the first run.


## Repository layout

```
src/incidentpilot/   api, graph, tools, retrieval, replay, eval, common, mcp_server.py
sandbox/             target system services, fault injector, Compose overlays, alert rules
sandbox/k8s/         kind config, manifests, rules, RBAC and chart values for the Kubernetes target
runbooks/            runbooks with front matter
configs/             allowlists, executor, models, topology, retrieval, PromQL templates, eval configs
scripts/             command-line entry points for the make targets, and the cluster and demo scripts
tests/               unit and integration tests, and the red-team payloads in tests/redteam
docs/                architecture overview and the runbook authoring guide
postmortems/         postmortems written when incidents close
results/             JSON artifacts written by the evaluation scripts
DECISIONS.md         every significant design choice with the alternatives considered
```
