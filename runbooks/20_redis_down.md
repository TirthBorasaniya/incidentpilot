---
id: redis-down
alerts: [ServiceDown, ServingErrorRateHigh]
root_cause_category: dependency_down
allowed_actions:
  - action: restart_service
    params: {service: redis}
  - action: escalate
verification_query: 'redis_up{service="redis"} == 0'
---

# Redis Feature Store Down

## Symptoms
- ServiceDown fires for `redis`, and ServingErrorRateHigh fires for `model-server`
  shortly after. ServiceDown on redis is the root alert; the model-server error
  rate is a symptom of the missing dependency.
- `redis_up == 0`.
- Requests fail with reason `feature_store_unavailable`.
- feature-worker logs "feature refresh failed" on every cycle.

## Common Causes
- The Redis container stopped or crashed.
- Redis was killed by the host for memory or was restarted without persistence.

## Diagnostic Steps
1. Check the exporter: `redis_up{service="redis"}`. A value of 0 confirms the outage.
2. Break errors down by reason: `sum by (reason) (rate(sandbox_request_errors_total[1m]))`.
   An outage shows `feature_store_unavailable` dominating, not `model_error`.
3. Compute the error ratio:
   `sum by (service) (rate(sandbox_requests_total{status="error"}[1m])) / sum by (service) (rate(sandbox_requests_total[1m]))`.
4. Check feature refresh outcomes: `sum by (status) (increase(sandbox_feature_refresh_total[5m]))`
   shows `status="error"` rising. This differs from a stalled worker, where no
   refresh attempts occur.
5. In model-server logs, find "prediction failed" with reason `feature_store_unavailable`
   and "error summary" events. In feature-worker logs, find "feature refresh failed".
6. Confirm the model version did not change: `changes(sandbox_model_version[30m]) == 0`.

## Recommended Actions
- restart_service with `service: redis`. Redis restarts empty; feature-worker
  repopulates the features within 30 s, after which predictions succeed.
- Escalate if Redis does not stay up after the restart.

## Contraindications
- Do not restart `model-server`; it is healthy and only reports the missing dependency.
- Do not roll back the model; the errors are not `model_error`.
- Do not restart `feature-worker`; it recovers on its next cycle once Redis is up.
- Do not scale `model-server`; more replicas fail the same way.

## Verification
- `redis_up == 1` for two consecutive polls, a "features refreshed" event appears,
  and the model-server error ratio drops below 0.05.

## Related Alerts
- ServiceDown
- ServingErrorRateHigh
- FeatureStalenessHigh
