---
id: model-rollback
alerts: [ServingErrorRateHigh]
root_cause_category: bad_deploy
allowed_actions:
  - action: rollback_model
  - action: escalate
verification_query: 'sum by (service) (rate(sandbox_requests_total{status="error"}[1m])) / sum by (service) (rate(sandbox_requests_total[1m])) > 0.05'
---

# Bad Model Deploy Requiring Rollback

## Symptoms
- ServingErrorRateHigh fires for `model-server`: more than 5 percent of requests fail.
- Failures carry reason `model_error` (or `model_unavailable`) and begin immediately
  after a new model version is loaded.
- The feature store is healthy and feature fetch latency is normal.

## Common Causes
- A corrupted or incompatible ONNX artifact was registered and activated, for example
  through the admin endpoint that switches the model version.
- The new version expects a different input shape than the stored features provide.

## Diagnostic Steps
1. Compute the error ratio:
   `sum by (service) (rate(sandbox_requests_total{status="error"}[1m])) / sum by (service) (rate(sandbox_requests_total[1m]))`.
2. Break errors down by reason: `sum by (reason) (rate(sandbox_request_errors_total[1m]))`.
   A deploy fault shows `model_error` dominating, not `feature_store_unavailable`.
3. Check for a recent version change: `changes(sandbox_model_version[30m]) > 0`, and
   read `sandbox_model_version_info{version}` and `sandbox_model_loaded_timestamp_seconds`.
4. In model-server logs, find "model loaded" with `version` and `previous_version`, or
   "model version switched by admin". The first "prediction failed" events with
   reason `model_error` should follow within seconds.
5. Rule out the feature store: `redis_up == 1` and normal
   `histogram_quantile(0.99, sum by (le) (rate(sandbox_feature_fetch_latency_seconds_bucket[1m])))`.

## Recommended Actions
- rollback_model: activates the previous registry version on model-server.
- Escalate to the model owner with the bad version number and the error samples
  from "prediction failed" (`reason`, `detail`).

## Contraindications
- Do not restart `model-server`. It reloads the same active version and the errors
  return.
- Do not restart `redis` or `feature-worker`; the feature path is healthy.
- Do not scale `model-server`; every replica serves the same bad version.

## Verification
- The error ratio drops below 0.05 for two consecutive polls, and
  `sandbox_model_version` shows the previous version.

## Related Alerts
- ServingErrorRateHigh
- ModelVersionMismatch
