# Postmortems

The agent writes `postmortems/{incident_id}.md` here when an incident closes, and links the file
in the Slack thread. Each has the sections Summary, Impact, Timeline in UTC, Root cause,
Detection, Resolution, Action items and Evidence appendix. The timeline, impact and appendix are
built by code from the audit log, PromQL and the evidence items, and every claim in the narrative
cites an evidence id that the incident retrieved.

Postmortems written while running the evaluation on recorded incidents go to `.tmp/`, not here.
Commit a postmortem only when it belongs to a benchmark incident whose results are committed.
