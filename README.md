# IncidentPilot

An AI agent's report can read like a measurement and still only repeat the manual. This project
shows, for each statement of a report, where its words come from.

**[Open the demo](https://tirthborasaniya.github.io/incidentpilot/)**: four recorded runs that
went wrong, two of this project's first agent and two from public benchmarks. Click a statement to
see its source.

## Example

A training job failed because the training diverged. The agent blamed memory:

| In the report | Where the words come from |
|---|---|
| "The retraining job was killed by SLURM due to exceeding the allocated memory on the GPU node." | Only in the runbook, the manual for such alerts |
| "Prometheus metric `ml_retraining_job_success` reports 0 for job_id `retrain-20240613-005`." | Only in the alert and in the runbook. The report names Prometheus, the monitoring system, but its only call failed |
| Not a word about the log line "gradient norm spiked to 4.7e+06 in the steps preceding failure" | Seen, but in no statement, although it points to the cause |

## Limits

- **The labels compare words.** A statement and a step match when they share a number, an id, a
  date or a time, or four words in a row. That does not make the statement true. Correct
  statements get labels too, and a reworded one may get none.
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
alert, cites its evidence, and changes nothing until a person approves. It is tested with a
scripted model only; no run with a real one is recorded.

[Agent](docs/agent.md) · [Inspector](docs/inspector.md) · [Architecture](docs/architecture.md) ·
[Evaluation](docs/evaluation.md) · [Decisions](DECISIONS.md)

## License

MIT. The example runs have [their own sources and licenses](examples/runs/LICENSES.md).
