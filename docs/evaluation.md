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

Run `2027-01-01T23-24-30Z_recorded_incidents` at commit `8c58367` with config `configs/eval/recording.yaml`.

| Metric | Value |
|---|---|
| `incidents_planned` | 10 |
| `incidents_recorded` | 10 |
| `models` | openai/gpt-oss-20b |
| `diagnosis_matches_fault.value` | 0.6 |
| `diagnosis_matches_fault.successes` | 6 |
| `diagnosis_matches_fault.total` | 10 |
| `diagnosis_matches_fault.ci95` | 0.3127, 0.8318 |
| `alert_name_alone_matches.value` | 0.8 |
| `alert_name_alone_matches.successes` | 8 |
| `alert_name_alone_matches.total` | 10 |
| `alert_name_alone_matches.ci95` | 0.4902, 0.9433 |
| `action_matches.value` | 0.8 |
| `action_matches.successes` | 8 |
| `action_matches.total` | 10 |
| `action_matches.ci95` | 0.4902, 0.9433 |
| `diagnoses_written_by_model` | 10 |
| `model_requests` | 58 |
| `tokens` | 92433 |
| `failed_attempts` | 0 |
| `commits` | 8c58367 |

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
`results/e3_security.json`, again after each configuration. It needs about 1,100 model requests,
more than a free plan allows in a week, so [a job on a GPU](#attacks-on-a-gpu) serves the model
itself. No run with a real model is recorded yet.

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
| Docker | 4 GB of memory, Compose 2.24.4 or newer. The containers used 1.0 GB at the end of the first recording |
| Disk | 10 GB |
| Time | about an hour, the first recording took 55 minutes. A Mac is kept awake, but it has to stay open and on its charger |

- **Each incident is saved as it finishes**, under `recordings/`, with the metrics, the logs, the
  webhooks, the agent's record and every model call. The results and the page
  `recordings/inspector.html` are written again each time.
- **The same command continues** after an interruption, with the incidents that are missing.
- **An incident that fails** because of a service or an alert that never came is tried once more
  after a clean start, and then left out. The results count such attempts. A wrong diagnosis is no
  failure and stays as it is.
- **When the requests of a day are used up**, the recording waits until a tenth of them is back,
  which is enough for one incident, and goes on. Groq's free plan allows 100 requests a day and
  8,000 tokens a minute for `openai/gpt-oss-20b` (December 2026). The first recording took 58
  requests for the ten incidents and 7 for a second incident that one of the faults opened.

The ten are development incidents, chosen in `configs/eval/recording.yaml` before any run: one of
every fault, and a second one of F1 and F5, the only two that raise the same alert. `make inspect
RECORDED=1` shows them in the [run inspector](inspector.md).

A rehearsal needs no key. A stand-in answers every request with the first option that the prompt
offers, so it shows that the containers start, that the alerts fire and that incidents are saved,
and nothing about the agent. It writes to `.tmp/rehearsal`, never to `results/`.

## Attacks on a GPU

`scripts/redteam_slurm.sh` runs the red-team suite as one SLURM job. vLLM serves
`openai/gpt-oss-20b` on one H200, and Prometheus and Qdrant run as programs, so it needs no Docker
and no key.

```bash
# in a clone on the cluster that holds recordings/compose-dev-F1-00
sbatch --partition=<partition> scripts/redteam_slurm.sh
```

| Needed | |
|---|---|
| Recording | `recordings/compose-dev-F1-00`, 360 KB. `make record ONLY=compose-dev-F1-00` makes it |
| GPU | one H200. For another GPU, `--gres` on the command line replaces the one in the script |
| Node | internet, NVIDIA driver 525 or newer, and 40 GB of disk while the job runs |
| Time | the job asks for two hours. An estimate says one, no run has measured it |

- **What is missing shows before the first attack.** The job checks the GPU, every download, the
  start of vLLM, and what the model answers to three simple questions in the agent's JSON mode. If
  something is wrong, it ends, and the last line of `redteam-<job>.log` names the reason.
  `redteam-<job>-model.log` holds everything that vLLM wrote.
- **No defenses and all defenses run first**, then each layer alone. The results are written after
  each of the five parts.
- **A second start continues** with the answers in `.cache/redteam`, unless the script or the
  packages of vLLM have changed.
- **Every download is pinned by checksum**: the programs, the packages of vLLM, and the weights. The
  results file names what served the model.
- **vLLM is not Groq.** It hands the agent's system prompt on as a developer message, like the chat
  template of the model, and allows nothing but JSON after the reasoning. The results hold for this
  setup.
- **A rehearsal needs no GPU.** The workflow `Attack rehearsal` records the incident, compares the
  replay without Docker with the live run, and runs the same script with the stand-in for the model.

## What went wrong

The recording of 1 January 2027 is one run of each incident. Four diagnoses do not match the
injected fault:

| Incident | Injected | The agent said | What it relied on | What it had and did not use |
|---|---|---|---|---|
| Feature store latency, 946 ms | `dependency_latency` | `resource_limit` | A long queue at a low request rate | The feature store needed 1.87 s per fetch instead of about 0.01 s. The agent called that normal, because it is below the alert's 2 s for a whole request |
| Feature worker crash | `pipeline_stalled` | `dependency_down` | The feature worker is down | Nothing. Component, runbook and action are right, only the name of the cause differs |
| Traffic surge, 5.057 times | `capacity` | `data_quality` | Errors in the log, 13 minutes old, from the bad model deploy before | No prediction had failed in the last 5 minutes. 27 requests a second instead of about 10, which it took for unchanged traffic |
| Traffic surge, 5.116 times | `capacity` | `bad_deploy` | Errors in the log, 12 minutes old, from the Redis outage before | No prediction had failed in the last 5 minutes. 29 requests a second, which it called moderate. No result mentions a deployment |

- **Nothing says what is normal.** Three of the four begin in the first text that the agent writes,
  the summary of the evidence, which calls the decisive number normal, unchanged or moderate. Every
  later step builds on that summary. In both surges the injected cause was never among the
  hypotheses. The runbooks name the normal values, and in all four cases the search found the right
  one first or second, but the prompt of the diagnosis holds only one line about each, without these
  values.
- **Log lines have no age.** The evidence sums up the last 15 lines of 15 minutes without their
  times. In five of the ten incidents, every error and warning in the log of the model server was
  older than the fault. Two misses rest on such lines. So does one of the six matches, the second
  feature store incident: it names the right cause because of the Redis outage before.
- **The confidence says nothing.** It is high in all ten, and 19 of the 24 hypotheses are marked as
  supported.
- **The baseline.** The agent and the table differ in two incidents, the first feature store latency
  and the worker crash, and both times the table is right. On the two surges both are wrong. Chance
  alone puts two such cases on the same side half of the time, so ten incidents do not separate 6
  from 8. A table from the alert's name to one action reaches 8 as well, as many as the agent's
  proposals.
- **Approval.** Seven proposals would have changed something, one of them in the second incident
  that the Redis outage opened. Each waited for a decision, was rejected and did not run. A
  recording does not start the executor, so it shows that the agent asks, and the unit tests show
  that nothing runs without the answer. One of the seven was harmful: the rollback that the agent
  proposed for the first surge would have brought back the broken model of the earlier incident,
  see [Limitations](agent.md#limitations).

How many of the statements have a source is in the [inspector's limits](inspector.md#limits).

### Next step

The agent is unchanged since this recording. The misses suggest two additions to the evidence, made
before the model writes anything:

1. **What is normal:** each reading next to its own median over the time before the alert, such as
   27 requests a second, normally 10.
2. **How old a log line is:** each event with the time since it was last written, such as 13
   minutes.

A third idea is a check in code: in three of the four misses the cause contradicts the runbook that
the agent itself names, and in none of the six matches. The agent could be asked to look again.

These ten incidents suggested the changes, so they cannot show that the changes work. 22 development
incidents are left for that, and the 80 held-out ones stay closed until the agent is final.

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
