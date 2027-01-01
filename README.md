# IncidentPilot

An AI agent's report can read like a measurement and still only repeat the manual. This project
shows, for each statement of a report, where its words come from.

**[Open the demo](https://tirthborasaniya.github.io/incidentpilot/)**: fourteen recorded runs. Ten
are incidents that this project's own agent investigated, four of them with a wrong diagnosis. Four
are older runs that went wrong, two of them from public benchmarks. Click a statement to see its
source.

## Example

A training job failed because the training diverged. The agent blamed memory:

| In the report | Where the words come from |
|---|---|
| "The retraining job was killed by SLURM due to exceeding the allocated memory on the GPU node." | Only in the runbook, the manual for such alerts |
| "Prometheus metric `ml_retraining_job_success` reports 0 for job_id `retrain-20240613-005`." | Only in the alert and in the runbook. The report names Prometheus, the monitoring system, but its only call failed |
| Not a word about the log line "gradient norm spiked to 4.7e+06 in the steps preceding failure" | Seen, but in no statement, although it points to the cause |

## Limits

- **The labels compare words.** A statement and a step match when they share a number, an id, a
  date or a time, or four words in a row. That does not make the statement true: when the agent
  calls a delay of 1.87 s normal, and that is the mistake, the label still confirms the number.
  Correct statements get labels too, and a reworded one may get none.
- **It has not been tested with people.** Nobody has measured whether the labels help a reader or
  mislead one.
- It does not name the step that went wrong.

## Run it

Python 3.11 or newer is enough:

```bash
git clone https://github.com/TirthBorasaniya/incidentpilot.git
cd incidentpilot
PYTHONPATH=src python3 scripts/inspect_run.py
```

Then open `.tmp/inspector.html`. [Your own runs](docs/inspector.md#your-own-runs) work too.

## The agent

The repository also holds an on-call agent for a machine learning service. It investigates an
alert, cites its evidence, and changes nothing until a person approves.

On 1 January 2027 it investigated ten staged incidents in a sandbox, one run each, with the free
model `openai/gpt-oss-20b`:

| Right in ten incidents | |
|---|---|
| The agent's diagnosis | 6 |
| Baseline: a table that knows only the name of the alert | 8 |
| The action that the agent proposed | 8 |

**The agent did not beat the table.** Ten incidents cannot separate 6 from 8 either: the two differ
in two incidents, and two coins land on the same side half of the time.

In three of the four wrong diagnoses the agent had the decisive number and called it normal or
moderate. Two of them blame errors that an earlier incident had left in the log, and so does one of
the six that are right. Every change that the agent proposed waited for an approval. A recording
rejects them all, so none ran.
[What went wrong, and the next step](docs/evaluation.md#what-went-wrong)

[Agent](docs/agent.md) · [Inspector](docs/inspector.md) · [Architecture](docs/architecture.md) ·
[Evaluation](docs/evaluation.md) · [Decisions](DECISIONS.md)

## License

MIT. The example runs have [their own sources and licenses](examples/runs/LICENSES.md).
