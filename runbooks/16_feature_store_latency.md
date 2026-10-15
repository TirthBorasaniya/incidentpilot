---
id: feature-store-latency
alerts: [ServingLatencyHigh]
root_cause_category: dependency_latency
allowed_actions:
  - action: escalate
verification_query: 'histogram_quantile(0.99, sum by (service, le) (rate(sandbox_request_latency_seconds_bucket[1m]))) > 2.0'
---

# Feature Store Latency Degrading Serving Latency

## Symptoms
- ServingLatencyHigh fires for `model-server`: request p99 above 2.0 s.
- Feature fetch p99 from Redis is hundreds of milliseconds or more, while it is
  normally a few milliseconds.
- Request rate is normal, about 10 requests per second, and `sandbox_traffic_target_rps`
  is unchanged.
- `sandbox_requests_in_flight` climbs because each request holds a slot while waiting
  on Redis, and model-server admits at most 2 concurrent requests.

## Common Causes
- Network latency between `model-server` and Redis. In the sandbox, model-server
  reaches Redis through Toxiproxy (`toxiproxy:6380` to `redis:6379`), and a latency
  toxic on that path delays every feature read.
- Redis itself is slow because of a blocking command or host contention.

## Diagnostic Steps
1. Confirm the alert: `histogram_quantile(0.99, sum by (service, le) (rate(sandbox_request_latency_seconds_bucket[1m])))`.
2. Measure feature fetch latency:
   `histogram_quantile(0.99, sum by (le) (rate(sandbox_feature_fetch_latency_seconds_bucket[1m])))`.
   A value of 0.3 s or more points at the dependency, not at model-server.
3. Rule out a traffic surge: `sum(rate(sandbox_requests_total[1m]))` should be near 10,
   and `sandbox_traffic_target_rps` should not have changed. In traffic-gen logs, the
   "traffic summary" event shows a normal `target_rps` and no "traffic controls changed"
   event.
4. Check `sandbox_requests_in_flight`; it rises toward the concurrency limit.
5. Confirm Redis is up: `redis_up == 1`. Errors with reason `feature_store_unavailable`
   should be absent or rare, which separates slowness from an outage.

## Recommended Actions
- Escalate to the feature store owner. Include the feature fetch p99, the request p99,
  the request rate, and the time the fetch latency started rising.
- No automated remediation applies; the fault is in the network path or the store.

## Contraindications
- Do not scale `model-server`. Extra replicas do not make a slow dependency faster and
  multiply the concurrent load placed on it.
- Do not restart `redis`. A restart drops all stored features and turns latency into
  errors until feature-worker repopulates them.
- Do not roll back the model; the model version has not changed.

## Verification
- Request p99 returns below 2.0 s and feature fetch p99 returns to its normal
  milliseconds range for two consecutive polls.

## Related Alerts
- ServingLatencyHigh
- ServingErrorRateHigh (if timeouts turn into failures)
