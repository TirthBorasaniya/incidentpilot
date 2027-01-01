# Run inspector

The inspector writes recorded runs of an AI agent as one HTML page. Each statement of the agent
stands next to the steps before it, with a label that names where its words come from. A click on
a statement opens the step and marks the shared words.

```bash
make inspect                          # the example runs
make inspect RUNS="one.json two.json" # your own run files
make inspect INCIDENT=<id>            # an incident of the agent, from data/agent/incidents.db
make inspect RECORDED=1               # the incidents that `make record` saved
```

Each command writes `.tmp/inspector.html`. For run files, `make` and `uv` are not needed:
`PYTHONPATH=src python3 scripts/inspect_run.py one.json two.json` uses only the standard library
of Python 3.11 or newer.

For a [recorded incident](evaluation.md#recording), the injected fault is known, so the page also
says whether the diagnosis matches it.

## Labels

| Label | Meaning |
|---|---|
| Seen in step 3 | A result of this run has the words |
| Only in the runbook | No result has them, only a text that holds in general, such as a runbook or a policy |
| Only in the alert | No result has them. The agent repeats what it was asked |
| Partly from the runbook | A result has some of the words, the runbook has others |
| Adds up | The number is a sum or difference of others in the same message |
| In no earlier step | No earlier step has the number or id: counted, computed or wrong |
| Names Prometheus, but its only call failed | The statement names a tool that never returned anything |
| Cites step 3: match | The evidence that the agent names has the words or the number |
| Cites step 3: no match | It does not. Read it: the statement may use other words |
| Cites step 3, which failed | The statement rests on a failed query |
| No label | Nothing earlier has the words |

Results that no statement uses are listed above the steps. The labels that begin with "Cites"
appear only for agents that name their evidence, as the agent of this repository does.

## How words are compared

Code compares the texts, no model takes part. A statement and a step match when they share one of
these:

- **a number** with three digits or a decimal point. Separators, trailing zeros and units do not
  matter: `$1,095.50` is `1095.5`.
- **an id**, such as `retrain-20240613-005`.
- **a date or a time**, however it is written: "May 17" is found in `2024-05-17`, and "5:00 PM"
  is `17:00:00`. A date such as 05/06/2024 is left alone, because the order of day and month
  differs between countries.
- **four words in a row**, of which two are not common words.

Only earlier steps count. The agent's own words are never a source, and an empty result is none
either, because it only repeats the question. In evidence that the agent can cite, a rounded
number and a percentage match too: "31%" is `0.3125`.

## Limits

- **A label compares words.** It does not show that a statement is true, and it is no error
  message. A count, a total over a table, a duration or "the next day" is in no earlier step even
  when it is right.
- **A reworded statement finds no source.** It gets no label, or "no match".
- **It has not been tested with people.** Nobody has measured whether the labels help a reader or
  mislead one.
- **The page does not name the step that went wrong.**

The agent of this repository made 228 statements in its ten recorded incidents:

| Statements | |
|---|---|
| 90 | share words or a number with a result of the run |
| 3 | share them only with the alert or a runbook |
| 99 | name their evidence, but in other words |
| 36 | share nothing with an earlier step and name no evidence |

Of the 36, 16 are the agent's own conclusions and actions. Read by hand, 13 of the other 20 are
right in other words, 5 repeat errors that an earlier incident had left in the log, and 2 are wrong:
both call the traffic of a surge normal. "In no earlier step" appears on 19 statements, and none of
these numbers is invented: all are rounded, converted, or from a query without a result.

The labels did not give the wrong diagnoses away. "Redis feature fetch latency remained normal at
1.87 s" is marked as a match, because the number is right and only "normal" is not. The list of
results that no statement uses did better in one case: in the first traffic surge it names the
reading that contradicts the diagnosis, no failed prediction in the last five minutes.

## Example runs

| Run | What the page shows |
|---|---|
| `incidentpilot_retraining.json` | Every statement repeats the runbook. The metric query was rejected, and no statement uses the one log line that points at the cause |
| `incidentpilot_feature_freshness.json` | The value that Prometheus is said to confirm comes from the alert. The query had failed |
| `tau_bench_retail_2.json` | A number of products that no earlier step contains, because the agent miscounted |
| `tau2_bench_retail_47.json` | Two totals. One adds up, the other does not |
| `compose-dev-F1-00.json` and nine more | All ten [recorded incidents](evaluation.md#what-went-wrong) of the current agent, right and wrong, in the order of the recording |

The first two are runs of the first agent (D-027), whose recordings hold only what the tools
returned. The next two are copies from public benchmarks. Sources, changes and licenses are in
[examples/runs/LICENSES.md](../examples/runs/LICENSES.md) and at the end of the page. A workflow
publishes the page on GitHub Pages when it changes on `main` (D-032).

## Your own runs

A run file holds the messages in the OpenAI chat format and a few words about the run:

```json
{
  "format": "messages",
  "run_id": "order-1042",
  "title": "When does the order arrive?",
  "origin": "Written for this document.",
  "outcome": "Wrong. The order arrives on May 19.",
  "question_name": "user's message",
  "reference_name": "policy",
  "recording": {
    "messages": [
      {"role": "system", "content": "Orders arrive within 5 days."},
      {"role": "user", "content": "When does order W-1042 arrive?"},
      {
        "role": "assistant",
        "tool_calls": [
          {"id": "call-1", "function": {"name": "get_order", "arguments": "{\"id\": \"W-1042\"}"}}
        ]
      },
      {
        "role": "tool",
        "tool_call_id": "call-1",
        "content": "{\"id\": \"W-1042\", \"arrives\": \"2024-05-19\"}"
      },
      {"role": "assistant", "content": "Order W-1042 arrives on May 18, 2024."}
    ]
  }
}
```

The answer gets two labels: "Seen in step 4" for the order and "In no earlier step: May 18" for the
day. `question_name` and `reference_name` are the words for the question and the general text in
the labels. Tools that return such a text, for example a search in a manual, are listed in
`recording.reference_tools`. A `url` that begins with `https://` becomes a link to the original.

A recording is untrusted text. The page escapes it, shows invisible characters by their code, runs
only its own script and loads nothing. It is a copy of the recording all the same, so look for
names, addresses and keys before you publish one.
