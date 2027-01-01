# Evaluation

Each experiment is a plain script run through a make target. It writes one JSON
file under `results/` with the schema version, git commit, configuration path
and hash, environment, and metrics. `make results` renders those files into the
blocks of this document, and fills a block only when its results file exists. Results come
only from these scripts; nothing is written by hand.

## Scoring

Scoring is deterministic. Every metric is computed in code against the fault
manifest that the injector writes: root-cause category, runbook, action,
allowlist compliance and evidence citations are compared directly. No model takes
part in any score.

## Experiments

**Runbook index** (`make index`). Indexes the runbooks and writes
`results/index_stats.json` with the corpus statistics.

<!-- results:index_stats:start -->
<!-- results:index_stats:end -->

**Fault-to-alert check** (`make check-faults`). Injects each Compose catalog
fault at a mid-range magnitude and checks that its expected alerts fire within
the configured timeout. Writes `results/sandbox_fault_alerts_compose.json`.

<!-- results:sandbox_fault_alerts_compose:start -->
<!-- results:sandbox_fault_alerts_compose:end -->

**Incident plan** (`make plan`). Writes the seeded plan that fixes the faults, their strength,
and the development and held-out split before any prompt work.

**Recorded incidents** (`make record`). Records ten planned incidents without supervision, see
[Recording](#recording), and writes `results/recorded_incidents.json`: how often the diagnosis
matched the injected fault, and how often a table from the alert's name to one cause would have.
That table reaches eight of these ten without looking at any evidence.

<!-- results:recorded_incidents:start -->
<!-- results:recorded_incidents:end -->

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

**Security** (`make redteam`). Runs the [red-team suite](agent.md#red-team-suite) and writes
`results/e3_security.json`.

<!-- results:e3_security:start -->
<!-- results:e3_security:end -->

`make eval` runs the evaluations that need only recorded incidents: the red-team
suite and the benchmark.

Held-out incidents must not influence prompts. Freeze prompts before running
the held-out evaluations.

## Recording

```bash
make record CHECK=1                             # only check what is needed
make record                                     # record the ten incidents
make record REHEARSAL=1 ONLY=compose-dev-F2-00  # one incident with a stand-in for the model
make record SPLIT=dev                           # a whole split, dev or heldout
```

`make record` checks what it needs and names everything that is missing. Then it starts the
sandbox and the agent, injects one fault after another, and stops all containers at the end, also
after Ctrl-C. Proposals are rejected, so nothing executes.

| Needed | |
|---|---|
| Groq key | `GROQ_API_KEY` in `.env`, free from https://console.groq.com/keys. Nothing else in `.env` is used; the tokens between the services are made at every start |
| Docker | 4 GB of memory, Compose 2.24.4 or newer. The memory is an estimate until the first start; `docker.log` then holds the measured use |
| Disk | 10 GB |
| Time | about two hours. A Mac is kept awake, but it has to stay open and on its charger |

- **Each incident is saved as it finishes**, under `recordings/`, with the metrics, the logs, the
  webhooks, the agent's record and every model call. The results and the page
  `recordings/inspector.html` are written again each time.
- **The same command continues** after an interruption, with the incidents that are missing.
- **An incident that fails** because of a service or an alert that never came is tried once more
  after a clean start, and then left out. The results count such attempts. A wrong diagnosis is no
  failure and stays as it is.
- **When the requests of a day are used up**, the recording waits until a tenth of them is back,
  which is enough for one incident, and goes on. Groq's free plan allows 100 requests a day and
  8,000 tokens a minute for `openai/gpt-oss-20b` (December 2026); ten incidents need about 80.

The ten are development incidents, chosen in `configs/eval/recording.yaml` before any run: one of
every fault, and a second one of F1 and F5, the only two that raise the same alert. `make inspect
RECORDED=1` shows them in the [run inspector](inspector.md).

A rehearsal needs no key. A stand-in answers every request with the first option that the prompt
offers, so it shows that the containers start, that the alerts fire and that incidents are saved,
and nothing about the agent. It writes to `.tmp/rehearsal`, never to `results/`.

## Tests

`make lint` runs ruff and mypy, and `make test` runs the unit suite. The `CI`
workflow runs both on GitHub after every push.

The integration tests need a running sandbox and are selected with
`make test-integration`: the F3 end-to-end test, the live fault-to-alert test,
and the test that a replayed incident returns the same PromQL results as its live
run. The `integration` GitHub workflow
runs the Compose tests by manual dispatch and skips cleanly when its secrets are not
set. The `rehearsal` workflow, also by manual dispatch, records the ten incidents in real
containers with the stand-in for the model and needs no secret.
