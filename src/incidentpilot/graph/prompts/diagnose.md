Write the diagnosis.
- root_cause_category: one category from the allowed list.
- summary: one or two sentences with concrete values, for example "Error rate rose from
  0.4% to 31% two minutes after model version 7 loaded."
- claims: each causal claim with the evidence ids that support it. Every id must be one of
  the evidence ids listed. Make no claim the evidence does not show.
- confidence: high when supported hypotheses agree and nothing contradicts them, medium
  when evidence is suggestive, low otherwise.
- runbook_id: the runbook from the retrieved list whose diagnostic signals match.
- root_alert: the alert that reflects the root cause; symptom_alerts: the other alerts in
  the incident that are consequences of it.
