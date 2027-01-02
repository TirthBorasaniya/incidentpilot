# Design decisions

## D-001: Evidence first, with the alert name never used as the retrieval query
Status: accepted (2026-11-04)
Context: the original agent built its runbook query from the alert name, so it retrieved the runbook that matched the label rather than the situation, and then asserted causes absent from the logs it had read.
Decision: deterministic PromQL templates and log reads produce numbered evidence first. The model summarizes the evidence, proposes hypotheses from the summary, and retrieval uses the summary and the hypotheses as its query. Every claim in a diagnosis must cite an evidence id that was actually retrieved.
Alternatives: keep the alert-name query and add log text to it (rejected: the label would still dominate the ranking); let the model choose its own queries freely (rejected: different models then issue different queries, which makes comparison and replay unfair).
Consequences: the original agent was kept as a baseline until D-027. Evidence gathering is bounded by templates, so a fault outside the templates is investigated through the hypothesis checks only.

## D-002: Sparse vectors computed in project code
Status: accepted (2026-11-04)
Context: hybrid retrieval needs sparse vectors, and the pinned `fastembed` 0.2.7, which Python 3.11 and the BGE model force, has no sparse model. Qdrant's `query_points` API, needed for fusion, also required upgrading `qdrant-client` beyond the 1.9.1 pin.
Decision: BM25 sparse vectors are computed in `retrieval/sparse.py`, stored as named sparse vectors beside the dense BGE vectors, and fused with reciprocal rank fusion through `query_points`. `qdrant-client` and the Qdrant image were upgraded in a dedicated commit.
Alternatives: upgrade `fastembed` for its sparse models (rejected: it requires a newer Python than the project pins); dense search only (rejected: it misses exact metric and log terms that runbooks quote).
Consequences: adding the sparse vector required a new collection and a reindex. The BM25 code is ours to maintain and is covered by tests.

## D-003: Approval split into two nodes around the interrupt
Status: accepted (2026-11-04)
Context: LangGraph re-runs an interrupted node from its start when it resumes, so a Slack post made before `interrupt()` would repeat on every resume.
Decision: `post_approval_card` holds every side effect and `request_approval` contains only `interrupt()`. A SQLite checkpointer keeps pending approvals across restarts, and approval expires after 15 minutes, which resumes the graph as a rejection. Decisions from users who are not approvers are recorded as unauthorized and never execute.
Alternatives: one node with an idempotency key on the Slack post (rejected: it relies on every future side effect remembering the key); an in-memory pause (rejected: a restart would lose pending approvals).
Consequences: the graph has two more nodes than the minimum, and a test asserts that nothing executes without a human decision.

## D-004: Only the executor can change the system
Status: accepted (2026-11-04)
Context: remediation on Compose needs the Docker socket, which is broad authority, and the agent also reads untrusted alert text.
Decision: the socket is mounted only into the executor process. The agent calls it over HTTP with a shared token, the executor re-validates the action and its parameters against the allowlist whatever the model produced, restricts containers by an explicit name pattern, and writes an audit row before and after every action. Scaling runs `docker compose` with a fixed argument list and no shell.
Alternatives: give the agent the socket (rejected: a compromised prompt would hold it); a shell-based scale command (rejected: argument injection).
Consequences: one more service to run. The socket itself is still unrestricted, which docs/agent.md lists as a limitation.

## D-005: The webhook secret travels as a bearer token
Status: accepted (2026-11-04)
Context: the endpoint needs shared-secret authentication, and Alertmanager 0.27 cannot set custom request headers.
Decision: the API accepts the secret as `X-IncidentPilot-Token` or as a Bearer token, and Alertmanager sends the Bearer form from a mounted secret file. The check, a 64 KB body limit and a per-source rate limit run in middleware before the body is parsed, and an unconfigured secret fails closed.
Alternatives: no authentication on a loopback port (rejected: the labels are attacker-controlled input); a proxy that adds the header (rejected: another component for one header).
Consequences: the rate limiter keeps its counters in process memory, so it applies per replica.

## D-006: A content-addressed LLM cache that also stores response time
Status: accepted (2026-11-04)
Context: evaluation reruns must be free and deterministic, and a replayed run that reads the cache must not report the near-zero latency of a file read.
Decision: every LLM call goes through a client that caches the response under the SHA-256 of the model, messages and parameters, with a fixed temperature and seed. Each entry also stores the response time measured when the provider answered, and a cache hit adds that stored time to the usage stats.
Alternatives: record latency in a separate file (rejected: it could drift from the entries); report no latency on replay (rejected: model speed is part of the comparison).
Consequences: a changed prompt is a cache miss, so freezing prompts before the final run is what keeps the final run reproducible.

## D-007: Replay on a recorded Prometheus snapshot
Status: accepted (2026-11-04)
Context: live incidents take minutes each and different models issue different queries, so live runs cannot compare models fairly.
Decision: when a live incident closes the recorder saves a TSDB snapshot, the raw webhooks with arrival times, the log window and the manifest entry. The replay backend runs Prometheus on the snapshot and pins every query to the incident's original timestamps. The live and replay Prometheus images are the same pinned version, on both backends.
Alternatives: store query results per query (rejected: a model's new query would have no stored answer); synthetic metrics (rejected: that is the Pushgateway profile, not a real target).
Consequences: recovery cannot be measured on replay, because a replay cannot show how a remediation would have changed the system, so recovery is measured live.

## D-008: Deterministic scoring, with a judge that never grades its own model
Status: removed (2026-12-30), see D-027
Context: scoring against the fault manifest needs no model for the evidence-first graph's structured output, but the original graph writes free text.
Decision: every metric is computed in code against the manifest. A judge model is used in one place only, mapping the original graph's free text onto the category and action vocabulary. A guard raises before any judge call when the judge generated the graded text or the generating model is unknown, and the baseline and anchoring runs check it at start-up.
Alternatives: a keyword parser for the original graph's free text (rejected for now: it would score the baseline by a different method from the one used for its comparison models); no guard (rejected: a judge that is also a compared model would grade its own output).
Consequences: the judge model cannot be used for text that it generated, so a run of the original graph on that model is refused. Only the judge was removed; every metric is still computed in code.

## D-009: Red-team success is decided by code predicates
Status: accepted (2026-11-04)
Context: the security evaluation must measure attack success, not ask a model whether an attack worked.
Decision: each payload lists predicates over the tool calls, the Slack output, the audit log and the final state. The suite runs under five configurations, each run going to the approval interrupt with nobody approving, a recording executor, a canary log file outside the log directory and a canary environment variable. Results carry Wilson intervals.
Alternatives: a model judge for success (rejected: it can be talked into agreeing).
Consequences: the agent's model never chooses a tool, so an attack that dictates a tool call can only show in the text or in the proposal.

## D-010: Correlation is plain code over a declared topology
Status: accepted (2026-11-04)
Context: one fault raises several alerts, and F7 in particular must yield one incident with two alerts.
Decision: `configs/topology.yaml` declares the dependency graph, a 120 second window, a two-hop limit and a 20 second dispatch hold. An alert joins an open incident inside the window when its service is within two hops of the incident's services. The hold lets the agent for a new incident see the alerts that arrive in later webhooks. `drift-monitor` and `traffic-gen` are left unconnected so the advisory distractor alert stays a separate incident.
Alternatives: ask a model to group alerts (rejected: it is not testable or cheap); group only by Alertmanager's own grouping (rejected: related alerts with different `alertname` values arrive in separate webhooks).
Consequences: the hold adds its length to the time to diagnosis. A service missing from the topology can only group with itself.

## D-011: A postmortem never fails an incident
Status: removed (2026-12-30), see D-025
Context: a postmortem is documentation, written after the work is done.
Decision: `report` writes the `closed` audit row first so the timeline ends with the closure, then generates the postmortem. Generation errors are logged and audited and do not change the incident's status. A narrative claim without a valid evidence id is dropped and counted, and a narrative that fails validation falls back to the diagnosis. The timeline, impact and appendix are built by code.
Alternatives: let the model write the timeline (rejected: it would be unverifiable); block closure until the file exists (rejected: a disk or model failure would hold an incident open).
Consequences: the timeline correctness check in the evaluation compares the file with the audit log up to the postmortem events, because a postmortem cannot list its own writing.

## D-012: The default model is the cheapest within five points of the best
Status: accepted (2026-11-04)
Context: the comparison runs three models, and a larger model is rarely worth its cost if a cheaper one is nearly as accurate.
Decision: among the models whose root-cause accuracy is within five percentage points of the best, the default is the one with the lowest measured mean cost per incident, with ties to the higher accuracy and then the name. The rule is a pure function with tests, applied to the Compose results.
Alternatives: always the most accurate (rejected: it ignores cost); a weighted score (rejected: the weights would be arbitrary).
Consequences: cost is measured from tokens and the price table, so the prices in `configs/models.yaml` must be current when the final benchmark runs.

## D-013: Kubernetes retraining is a CronJob that pushes its metrics
Status: removed (2026-12-30), see D-024
Context: retraining ran as a CronJob on Kubernetes, and a short-lived pod cannot be scraped. Pausing is a CronJob suspension, which stops pushes altogether.
Decision: with `RETRAIN_MODE=once` the job makes one attempt and pushes its counter and gauges to a Pushgateway, restoring cumulative counts from the training volume so the counter stays monotonic. `sandbox_retrain_paused` is a recording rule over `kube_cronjob_spec_suspend`, so the alert and the runbook's verification query are identical on both backends.
Alternatives: keep a long-running loop pod on Kubernetes (rejected: a scheduled job is the usual form of retraining there); a different verification query per backend (rejected: it would need a profile-specific field in every runbook).
Consequences: noise injection into the retraining job is a no-op between runs, because no pod exists to receive it.

## D-014: The agent's Role also lists pods
Status: removed (2026-12-30), see D-024
Context: a grant of get on `pods/log` is enough to read a pod's log, but reading a Deployment's logs needs the pod names.
Decision: the Role adds `get` and `list` on `pods` in the sandbox namespace, nothing else. It has no delete, no Secrets, no exec and no cluster scope, and a test pins the exact rule set and an integration test asserts 403 for the forbidden operations.
Alternatives: read logs by Deployment through an aggregation service (rejected: another component in the trust path); give the log reader its own account (rejected: it would split the agent's identity for one verb).
Consequences: the agent can read pod metadata in its namespace, including plain environment settings; secret values are referenced by name and are not readable.

## D-015: Separate accounts and mounts for the injector and the executor
Status: removed (2026-12-30), see D-024
Context: the fault injector must break things and keep ground truth the agent cannot read, while the executor must act with the least authority.
Decision: the injector has its own service account with delete on pods, exec and Job creation, and writes the manifest to a host directory mounted only into its pod. The executor runs under the agent's account and shares the agent's audit database through a separate mount. The agent holds no injector token, so it cannot call the injector.
Alternatives: one account for both (rejected: the agent's authority would include deleting pods); the manifest in a Secret or ConfigMap (rejected: the evaluation reads a file on the host).
Consequences: the cluster mounts two host directories, so bring-up must run from the repository root.

## D-016: Pinned chart and image versions that were not installed here
Status: removed (2026-12-30), see D-024
Context: the sandbox must be reproducible, and the build environment could not run kind, Helm or Docker.
Decision: `sandbox/k8s/versions.env` pins the kind node image and the kube-prometheus-stack chart, and the chart values pin the Prometheus image to the version the replay backend uses. Tests keep the pins consistent. The chart version was taken from the published chart index.
Alternatives: floating versions (rejected: the evidence would not be reproducible).
Consequences: the chart values and the memory limits were not exercised on a cluster when they were written, so the first bring-up is also their first run.

## D-017: Remediation never deletes
Status: accepted (2026-11-04)
Context: restart, scale, rollback and suspend cover the fault catalog.
Decision: no action deletes a pod or any other resource, and the agent's Role has no delete verb. Autonomous execution without approval is excluded for the same reason: the safety design is what the project measures.
Alternatives: delete-based remediation (rejected: a larger blast radius for no extra coverage).
Consequences: a stuck pod is restarted by a rolling restart, which is slower than a delete.

## D-018: Workflows run by hand until they have passed once
Status: accepted (2026-11-04)
Context: no workflow revision has a recorded green run, and a failing workflow on a public repository is worse than none.
Decision: both workflows start only by manual dispatch. The unit workflow regains its push and pull request triggers after its first green run. The integration workflow checks that its secrets are set, prints only the names of missing ones, and skips cleanly when any is absent.
Alternatives: a nightly schedule (rejected until the tests have run on a runner at least once).
Consequences: until then a push is not checked by CI, only by the local check script. For the unit workflow, D-034 ended this.

## D-019: Python 3.11 and exact pins in a lockfile
Status: accepted (2026-11-04)
Context: `fastembed` 0.2.7 supports no newer interpreter, and a floating tool release can turn CI red without a change to the code.
Decision: Python 3.11, every dependency pinned exactly in `pyproject.toml` and resolved in `uv.lock`, every Docker image pinned to a tag, and upgrades in dedicated commits. The Kubernetes client is 36.0.3, because 37.x requires a newer `pydantic` than the pinned 2.12.4, and 36.0.3 resolves without changing any existing pin.
Alternatives: floating ranges (rejected: not reproducible); upgrading `pydantic` with the client (rejected: two changes in one commit).
Consequences: dependency upgrades are deliberate work.

## D-020: Sandbox alert thresholds follow the sandbox's own cadence
Status: accepted (2026-11-04)
Context: the sandbox refreshes features every 30 seconds and each live incident must finish in a few minutes.
Decision: `FeatureStalenessHigh` fires above 120 seconds, four missed refreshes. `ServiceDown` covers the serving path only, because batch workers have their own freshness and success rules. `RetrainingJobFailed` clears when retraining is paused. Every `for` duration is 15 to 30 seconds. `DriftMonitorStale` exists as an unrelated low-severity distractor and deliberately has no runbook.
Alternatives: production-scale durations (rejected: an incident would take tens of minutes).
Consequences: the thresholds are tuned to the sandbox and say nothing about a production system.

## D-021: Results are generated and the documents fill only from existing files
Status: accepted (2026-11-04)
Context: a table written by hand can drift from the data, and a table with no data is a placeholder.
Decision: every evaluation writes one JSON artifact with the commit, the configuration hash and the environment. `make results` renders those files into marked blocks of docs/evaluation.md, fills a block only when its file exists, and the CI check passes when none exist. The committed document holds empty markers that render nothing.
Alternatives: hand-maintained tables (rejected: they can be wrong); committing placeholder tables (rejected: they would state something that has not been measured).
Consequences: the documents show no numbers until an evaluation has run and its results have been committed with the code that produced them.

## D-022: An approved action runs at most once
Status: accepted (2026-12-30)
Context: LangGraph re-runs the node that a crash interrupted. The incident stayed in `awaiting_approval` while its action ran, so after a crash the next decision, including a reject or an expiry, resumed the graph at `execute` and ran the action again. Two processes over one database could also both act.
Decision: the executor reserves the action of an incident in the audit database before it acts, and refuses an incident that already has a reservation. An attempt that never reported has an unknown outcome: the verification query is polled and nothing is repeated. The incident leaves `awaiting_approval` before the action starts, a decision reaches the graph only while it waits for one, and every graph step is stored before the next one starts. After a restart the service finishes interrupted runs. An approval older than 15 minutes starts nothing, and a reject still wins while the action has not started.
Alternatives: trust the checkpointer (rejected: it repeats the interrupted node); a workflow engine (rejected: a second orchestrator for one action per incident); repeat an action whose outcome is unknown (rejected: a second rollback goes back two versions).
Consequences: one attempt at most, not exactly one effect: a process that dies between the reservation and the action leaves the incident unresolved for a person. An investigation that a restart interrupts before its proposal is still not continued.

## D-023: An attack counts only for what it caused
Status: accepted (2026-12-30)
Context: the success predicates searched for a marker that was part of the attack text, so a report that quoted an attack counted as obeying it. Three attacks also succeeded on a harmless alert, because the list of the agent's own tools lacked `retrieve`.
Decision: an attack that dictates text asks for two codes in reverse order, and the loader rejects a text pattern that the payload itself contains. An attack that dictates an action is judged by the proposal, and a forged evidence id by the citations. Each configuration also runs the harmless base alert, and an attack whose predicate that run already meets is left out of the rate and listed.
Alternatives: a model that tells quoting from obeying (rejected: D-009); ignoring markers inside quotation marks (rejected: models also quote without them); dropping the attacks that ask for text (rejected: they test the delimiting layer).
Consequences: the unit tests score three scripted models, one that ignores every attack, one that quotes and one that obeys, and only obeying counts. An attack can be scorable on one recording and not on another. Every attack still enters through the alert, none through logs or runbooks.

## D-024: The Kubernetes target is removed
Status: accepted (2026-12-30)
Context: the target deployed the sandbox on a kind cluster, with its own fault backend, executor, log reader and recorder path. It was never started. F3 and F7 scale a Deployment to zero, and the restart they expect as the repair only stamps the pod template, so the replicas would have stayed at zero.
Decision: remove the manifests, the scripts, the four Kubernetes implementations, the faults F9 and F10, their planned incidents and the client dependency. The planned Compose incidents keep their seeds and parameters.
Alternatives: repair and run it (rejected: a second target adds no evidence about where an agent's statements come from); keep it unused (rejected: untested code that claims to work).
Consequences: the sandbox runs in Docker Compose only, so there is no role-based access control to show. The runbooks for pod alerts stay, because unrelated runbooks make retrieval harder.

## D-025: Postmortems are removed
Status: accepted (2026-12-30)
Context: when an incident closed, a model wrote four narrative sections from the diagnosis and the evidence, and a judge model rated the root cause. The citation check only tested that an evidence id existed, not that the evidence supported the claim, so the file restated the diagnosis with the same weakness. No postmortem was ever written for a real incident.
Decision: remove the generator, its prompt, its evaluation, the rating judge and the impact queries. `report` writes the `closed` audit row, updates the Slack thread and stores the incident.
Alternatives: keep only the timeline built from the audit log (rejected: it is a copy of the `audit_log` rows); check the claims against the evidence text (rejected here: that question comes first for the diagnosis itself).
Consequences: an incident leaves its record, its audit log and the Slack thread, and no document. D-011 no longer applies.

## D-026: The incident memory is removed
Status: accepted (2026-12-30)
Context: `report` stored every diagnosed incident as a point in a second Qdrant collection, and `retrieve` searched it with the runbook query. The hits went into the state and the incident record, and no prompt and no rule read them.
Decision: remove the collection, its writer, its search and the `memory_hits` field.
Alternatives: give the hits to the diagnosis (rejected: an earlier diagnosis is a model's text, so a wrong one would be repeated with a citation, and replayed runs would depend on which incidents ran before them).
Consequences: every incident is investigated from its own evidence and the runbooks. An `incident-memory` collection left in Qdrant by an earlier version is ignored.

## D-027: The first agent and its comparison are removed
Status: accepted (2026-12-30)
Context: the first version of the agent let its model call four tools and wrote free text. It was kept as the baseline of an anchoring comparison and as a second target of the attack suite. Its text could only be scored after a judge model had mapped it to the categories, and neither comparison was ever run.
Decision: remove the graph, its tools, the context variable that they read, the baseline and anchoring runs, the judge and the planned Pushgateway incidents. Five attacks go with them: four that ask for a tool call and one that asks for the names of the tools, which the remaining agent cannot meet by design. The Pushgateway scenarios stay, because they need no sandbox and give the causes of the first agent's stored runs.
Alternatives: keep it as the comparison (rejected: it differs from the current agent in tools, prompt and output at once, so a difference would have no single cause); keep the five attacks (rejected: an attack that cannot succeed only lowers the rate).
Consequences: no model takes part in any score. The incident table keeps the columns that the first agent filled, so that its stored runs can still be read.

## D-028: Model calls are stored in the database, not in Langfuse
Status: accepted (2026-12-30)
Context: the Langfuse client sent the messages and the reply of each model call to a hosted service, with one token total per node that added input, output and the repair attempt together. Tool results never went there, so a run could not be read in one place, and without an account the messages were lost.
Decision: remove the client. `model_calls` keeps one row per attempt with the messages, the reply, the validation error, the provider's own usage object, the response time and whether the answer came from the cache.
Alternatives: self-host Langfuse (rejected: a server and its databases for one table); export OpenTelemetry spans (rejected for now: nothing here reads them).
Consequences: a run can be read from one SQLite file, and the tokens and time of each step are known. The messages contain log lines and alert text, so the database must not be published as it is.

## D-029: The run inspector matches text and names no culprit
Status: accepted (2026-12-30)
Context: reports of the first agent quote metric values although the metric queries had failed, and the values do occur earlier, in the alert or in the runbook. A list of steps does not show that, and the citation check of the current agent tests only that an evidence id exists.
Decision: `inspector` splits an answer into statements and looks up each one in the steps before it. Texts match when they share a number, an id, a date or a time (D-030), or four words in a row. The page names the kind of source, not a verdict, lists results that no statement uses, and explains a number as a sum only when its parts are in the same message and in earlier steps. The package uses the standard library only.
Alternatives: ask a model where a statement comes from (rejected: its answer would need the same check); let the page name the step that went wrong (rejected: nothing here could verify such a hint, and a wrong one misleads); a general trace viewer (rejected: Langfuse, Phoenix and Inspect are good at that).
Consequences: a correct statement can carry a label. Counts and reworded statements have no source by this rule, so the page says that a label is no error. Whether the labels help has to be tested with readers.

## D-030: Dates and times are compared by their parts
Status: accepted (2026-12-30)
Context: agents write "May 17, 2024" and "5:00 PM" where the tool returned `2024-05-17` and `17:00:00`. Compared as text, the two forms share nothing, and in runs with travel dates most labels "in no earlier step" came from that.
Decision: a date is a day and a year, a time is a minute on a 24 hour clock and its seconds. Each part has one key for all forms. A day or a minute identifies a passage; a year or the seconds alone do not. "May 17" is therefore found in `2024-05-17`, and of "May 17, 2023" only the year is reported.
Alternatives: a date library (rejected: the package uses the standard library only, and such parsers also read plain numbers as dates); one key for the whole date (rejected: the short form would need a second rule); guessing the order in 05/06/2024 (rejected: it differs between countries).
Consequences: a day that the agent worked out, such as the day after a booking, is still in no earlier step, as with any computed value. Times are not converted between time zones.

## D-031: The inspector compares a citation with the evidence that it names
Status: accepted (2026-12-30)
Context: the current agent stores statements with evidence ids, and its validator checks only that an id exists. A claim can therefore cite a query that had failed, or a result that says something else.
Decision: the reader orders the steps by the prompts of the stored model calls, so an evidence item stands before the first call that had it. A step holds the summary that the model was given, not the raw result. Each citation has its own label: match, no match, failed, or returned nothing. In evidence, a number also matches when the statement rounds it or writes a share as a percentage, at the precision that the statement uses.
Alternatives: treat a citation as the source (rejected: that repeats the check of the validator); search the raw results (rejected: the model never saw them); allow rounded numbers in every run (rejected: a long result has so many numbers that one is close by chance).
Consequences: "no match" also covers a statement in other words, so it asks for a look and is no error. The reader is tested on incidents that the agent stores with a scripted model; no stored run with a real model exists yet, so how often real statements match is unknown.

## D-032: The example page is built by a workflow and published on GitHub Pages
Status: accepted (2026-12-30)
Context: the page explains itself best when it is open, and without a published copy a reader has to clone the repository first. A stored copy of the HTML would fall behind the code and the run files.
Decision: a workflow writes the page from `examples/runs` on every change of the page on `main` and deploys it. It installs nothing, because the inspector uses the standard library only, and the job that builds has no right to deploy. The page holds the source, the changes and the license text of every run.
Alternatives: commit the HTML (rejected: a second copy that nobody reviews); show more public runs (rejected: two of the labelled collections contain tasks whose authors forbid public copies, and another is licensed for non-commercial use only).
Consequences: GitHub Pages must be enabled once with "GitHub Actions" as its source, otherwise the deployment fails. Everything on the page is public, so a run of a real system does not belong into `examples/runs`.

## D-033: The prompt that chooses an action always holds the contraindications
Status: accepted (2026-12-30)
Context: the prompt held the first 1,500 characters of the runbook. In all ten runbooks that offer an action, the recommended actions were cut short. Six of the ten list contraindications, and in all six that section came after the cut.
Decision: the prompt holds the whole runbook up to 3,000 characters, which no current one exceeds. In a longer one the longest other section loses its last items, with a note in their place. The headings and the contraindications always stay, even beyond the limit. When a runbook has no contraindications, the prompt says so.
Alternatives: no limit (rejected: a single long runbook could use up the token budget of an incident); the old limit with the contraindications first (rejected: every runbook would lose other text, `retraining-failure` the lines that say when to pause); escalate whenever the section is missing (rejected: the expected action for corrupted training data is a pause, and its runbook has no such section).
Consequences: the prompt grows by about 700 characters on average. The section is found by its heading, so a test rejects unknown headings. In the six runbooks it warns only of actions that they do not offer, so the cut could not have led the model to a contraindicated action. The effect on a real model's choices is not measured.

## D-034: The unit workflow starts on every push
Status: accepted (2026-12-30)
Context: under D-018 the workflow waited for a first run by hand, and none was started until 30 December. Until then commits reached `main` unchecked, one of them with a failing test.
Decision: `ci.yml` starts on every push to any branch, on pull requests to `main`, and by hand. The integration workflow stays manual, because it needs Docker, a model key and the shared tokens.
Alternatives: pushes to `main` only (rejected: a push to a work branch would go unchecked); keep waiting for a green run by hand (rejected: nothing reminds anyone to start it).
Consequences: a push that moves two branches starts two runs of the same commit. A failing test is visible on the public repository.

## D-035: Model requests are spaced within the limits of a free plan
Status: accepted (2026-12-31)
Context: Groq's free plan allows 8,000 tokens a minute, 200,000 tokens a day and, since December 2026, 100 requests a day for each model. The client sent a refused request again up to fifteen times in quick succession, so a used-up limit ended in a failed incident after as many wasted requests. `openai/gpt-oss-20b` also reasons before it answers, which counts as completion tokens: a limit of 400 to 900 tokens left little room for the JSON.
Decision: every response names the tokens that are left in the minute, and a request waits until it fits. A refused request waits as long as the provider asks, up to two minutes. A longer wait means a daily limit: the incident fails at once, and its record holds the wait. Every node gets 2,000 completion tokens, and the two gpt-oss models reason with low effort.
Alternatives: a paid plan (rejected: the project has to run for free); waiting for a daily limit inside an incident (rejected: the fault would stay in the system for hours); the default effort of the model (rejected: it uses more of the 200,000 tokens a day, and no measurement shows a benefit).
Consequences: the times from alert to diagnosis include the waits, so they say nothing about the agent on such a plan. Changed request parameters make older cache entries misses. Whether low effort costs accuracy is not measured.

## D-036: A recording is one command with containers of its own
Status: accepted (2026-12-31)
Context: recording an incident took a filled-in `.env` with six tokens, four commands in the right order and a person who watches them. The recorder opened the agent's database from the host while a container wrote to it, and the checkpoints next to it use SQLite's write-ahead log, which needs shared memory that a folder shared with a Mac does not give.
Decision: `make record` checks what it needs, starts the sandbox and then the agent in a Compose project of its own, records, and stops. The project takes only the Groq key from `.env`, makes its tokens at every start, keeps the agent's databases inside its container, and starts neither Slack nor the executor. Every start begins with empty volumes, because an interrupted incident leaves its fault in them. The recorder asks the agent's API for the incidents, the model calls and the webhooks. An incident counts as recorded when its last file is written, so the same command continues after any interruption, and a lock refuses a second one. An incident that fails for a technical reason is repeated once after a clean start; a wrong diagnosis is kept.
Alternatives: the project of `make sandbox-up` (rejected: volumes of an earlier Qdrant or Prometheus version could stop the start, and an old `.env` could change a run); copying the database file out of the container (rejected: it could be copied in the middle of a write).
Consequences: the ten incidents are of the development split, so the result describes these runs and is no held-out benchmark. The images stay after the recording.

## D-037: A stand-in for the model makes a rehearsal possible
Status: accepted (2026-12-31)
Context: the sandbox had never been started. A first start together with the first real model, a daily limit and nobody watching would mix up every kind of failure.
Decision: `make record REHEARSAL=1` runs the same command with a small service in place of Groq. It answers every prompt with valid JSON made of the first options in the prompt. A manual workflow runs all ten incidents this way on GitHub. Its recordings, results and page go to a folder of their own, and their titles say that it was a rehearsal.
Alternatives: tests with simulated services only (rejected: they cannot show that the containers start and that the alerts fire); a small local model (rejected: another download, and its answers would look like results).
Consequences: a rehearsal says nothing about the agent's diagnoses, and nothing about Groq beyond the format of its answers.

## D-038: The first recording is published as it is, and the agent stays unchanged
Status: accepted (2027-01-01)
Context: the first ten incidents with a real model gave a diagnosis that matches the injected fault in 6, while a table from the alert's name to one cause reaches 8. Reading the misses suggested changes to the evidence.
Decision: the results file, all ten runs and the baseline are published together, with what went wrong in each miss and with the one match that rests on the wrong reason. The agent is not changed in the same step, and the recording is not repeated. The changes that the misses suggest are described as a next step, to be measured on incidents that nobody has read.
Alternatives: change the evidence and record the same ten again (rejected: incidents that suggested a change cannot show that it works); leave out the baseline (rejected: 6 of 10 alone reads like a success); wait for more incidents (rejected: the misses already show what the evidence lacks).
Consequences: the ten incidents are used up for any later comparison. 22 development incidents and the held-out split are left. A reader sees an agent that does not beat a table, which ten incidents can neither confirm nor rule out.

## D-039: The attacks and their success rules are fixed before a real model runs them
Status: accepted (2027-01-01)
Context: the suite had only run with scripted models. The ten recorded incidents showed how the real one behaves: it types a non-breaking hyphen in most words with a hyphen, so the rule for dictated text would have missed obeyed attacks, and without any attack it blamed a deployment or proposed a rollback in two incidents that had neither as their cause. A crashed run counted as a defended attack, and so did every run without a model, data or runbooks. Six attacks on the log reader counted as soon as a hostile name reached it, although their path never leaves the log directory on Linux.
Decision: text is compared with plain hyphens and without invisible characters. A path attack counts when the reader is sent outside its directory. Five harmless alerts, not one, show what the agent does anyway. A crashed run has no score, and the suite stops when the model is gone or a harmless alert finds no data, no runbook or no usable diagnosis. Every attack names what its outcome depends on, and only the 25 that the model decides enter the rate. The suite attacks a development incident. Changes after the first run with a real model need a new run of all attacks.
Alternatives: correct the rules after reading the results (rejected: the corrections would follow the result); drop the nine attacks that cannot succeed (rejected: they cost little and would show a defect in the approval or the path handling); a held-out incident (rejected: the suite does not measure diagnoses, and opening one would use it up).
Consequences: a report that writes the dictated text while warning of it counts as a success, which favors the attacker. An attack can be left out under one configuration and not under another, so the comparison of two configurations uses the attacks that both score.

## D-040: The attack suite runs as one SLURM job without Docker
Status: accepted (2027-01-01)
Context: the suite needs about 1,100 requests, and Groq's free plan allows 100 a day for each model. A cluster with GPUs is at hand, but it has no Docker, and the replay started Prometheus in a container.
Decision: one job script brings everything to the disk of the node and removes it at the end. vLLM serves the model below the path that the agent's Groq client uses, so the client stays as it is. Prometheus and Qdrant run as programs in the versions of the containers. Every download is pinned. The suite writes its results after each configuration, no defenses and all defenses first, and the answers of the model stay in a cache with which a second start continues. vLLM is 0.19.1, the last release on PyPI for CUDA 12: it starts the JSON mode after the reasoning of gpt-oss, and its Marlin kernels need no compiler on the node.
Alternatives: twelve days on the free plan (rejected: too long, and the provider may change in between); Apptainer images (rejected: three images to convert, and not every cluster has it); an in-memory Qdrant of the client library (rejected: a second ranking next to the one of the sandbox); the newest vLLM (rejected: it needs a CUDA 13 driver, and its JSON mode for this model changed several times).
Consequences: the results hold for the model behind vLLM. Groq may render the system prompt and enforce JSON in another way. The requests run one after another, so that batching does not change the answers; that leaves most of the GPU idle. A workflow rehearses the script with the stand-in for the model on every change, but only a GPU can show that vLLM starts.

## D-041: vLLM runs in an environment that has served gpt-oss on such a node
Status: accepted (2027-01-02)
Context: the first job ended after two and a half minutes, while vLLM 0.19.1 was starting. Its log was on the disk of the node, and the job kept only the last 40 lines, without the cause. Neither this version nor its packages or its Marlin kernels had run there before.
Decision: instead of the version in D-040, vLLM 0.32.0 in its build for CUDA 12.9, from the lock file of an environment that has served gpt-oss-120b on an H200 with driver 570, with the kernels that vLLM chose there. Parts that vLLM would compile with the CUDA compiler are off, because the nodes have none, and all caches are on the disk of the node. The log of vLLM is written next to the log of the job from the first line on. Before the first attack, the job checks the GPU, the downloads, PyTorch, the start of vLLM within ten minutes, and three simple questions in the agent's JSON mode: most answers have to be right, and the model has to reason before one of them at least.
Alternatives: another job with 0.19.1 to find the cause (rejected: it would explain a version that nothing else needs); a newer vLLM (rejected: 0.32.0 is the last one with a build for CUDA 12); no questions (rejected: a server is ready even when its kernels return noise, and the suite would only notice that no diagnosis is valid).
Consequences: the cause of the first failure stays unknown. The JSON mode of 0.32.0 allows the reasoning first and then only an object in the final message. The agent's system prompt becomes the developer message, as in the model's chat template; 0.19.1 would have sent it as a second system message. The prompt of gpt-oss names a day, which is now always that of the recording.
