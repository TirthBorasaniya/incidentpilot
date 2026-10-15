---
id: feature-pipeline-stalled
alerts: [FeatureStalenessHigh]
root_cause_category: pipeline_stalled
allowed_actions:
  - action: restart_service
    params: {service: feature-worker}
  - action: escalate
verification_query: 'time() - max by (service) (sandbox_feature_store_last_update_timestamp_seconds) > 120'
---

# Feature Pipeline Stalled

## Symptoms
- FeatureStalenessHigh fires: the feature store has not been refreshed recently.
- `feature-worker` normally refreshes features in Redis every 30 s and sets
  `sandbox:features:last_update_ts`; the age of that timestamp keeps growing.
- Serving continues on stale features, so latency and error rate are often normal.

## Common Causes
- The `feature-worker` process stopped or exited.
- The worker is running but its refresh loop is stuck.

## Diagnostic Steps
1. Measure feature age:
   `time() - max by (service) (sandbox_feature_store_last_update_timestamp_seconds)`.
   Values above 120 s mean at least four refreshes were missed.
2. Check whether the worker is alive: `up{job="feature-worker"} == 0`, or the
   feature-worker scrape target is missing entirely.
3. Check refresh outcomes: `sum by (status) (increase(sandbox_feature_refresh_total[5m]))`.
   A stalled worker shows no increase at all, which differs from a rising
   `status="error"` count.
4. In feature-worker logs, confirm that "features refreshed" events have stopped.
   The absence of "feature refresh failed" events means the worker is not running,
   not that Redis is failing.
5. Confirm Redis is healthy: `redis_up == 1`. If Redis is down, use the redis-down
   runbook instead.
6. model-server may log "feature store freshness unavailable".

## Recommended Actions
- restart_service with `service: feature-worker`. The first refresh runs within
  30 s of startup.
- Escalate if the worker stops again after the restart, with the last log lines.

## Contraindications
- Restarting `redis` does nothing for a stopped worker and drops all stored features.
- Restarting or scaling `model-server` does nothing; it is a consumer of the stale data.
- Rolling back the model does nothing; the model is not involved.

## Verification
- Feature age falls below 120 s for two consecutive polls, and new "features
  refreshed" events appear in feature-worker logs.

## Related Alerts
- FeatureStalenessHigh
- ServiceDown (feature-worker)
