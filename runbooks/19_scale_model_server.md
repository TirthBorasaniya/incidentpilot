---
id: scale-model-server
alerts: [ServingLatencyHigh]
root_cause_category: capacity
allowed_actions:
  - action: scale_service
    params: {service: model-server, replicas: 3}
  - action: escalate
verification_query: 'histogram_quantile(0.99, sum by (service, le) (rate(sandbox_request_latency_seconds_bucket[1m]))) > 2.0'
---

# Traffic Surge Exceeding Model Server Capacity

## Symptoms
- ServingLatencyHigh fires for `model-server`: request p99 above 2.0 s.
- Request rate is several times normal. Baseline traffic is about 10 requests per
  second; a surge brings `sandbox_traffic_target_rps` to around 50.
- `sandbox_requests_in_flight` is high and requests queue.
- Feature fetch latency is normal, and there are no feature store errors.

## Common Causes
- A genuine increase in client demand.
- traffic-gen rate multiplier raised, visible as a "traffic controls changed" log
  event with `rate_multiplier` above 1.

## Diagnostic Steps
1. Confirm the alert: `histogram_quantile(0.99, sum by (service, le) (rate(sandbox_request_latency_seconds_bucket[1m])))`.
2. Measure load: `sum(rate(sandbox_requests_total[1m]))` and `sandbox_traffic_target_rps`.
   A value near 50 against a baseline near 10 identifies a capacity fault.
3. Check that the dependency is fast:
   `histogram_quantile(0.99, sum by (le) (rate(sandbox_feature_fetch_latency_seconds_bucket[1m])))`
   stays in the low milliseconds. High fetch latency points to feature-store-latency instead.
4. Check `sandbox_requests_in_flight` and `sum by (reason) (rate(sandbox_request_errors_total[1m]))`;
   `feature_store_unavailable` should be absent.
5. In traffic-gen logs, read "traffic summary" (`target_rps`, `in_flight`, `outcomes`)
   and "traffic controls changed" (`rate_multiplier`).

## Recommended Actions
- scale_service with `service: model-server, replicas: 3`. Each replica admits at
  most 2 concurrent requests with about 50 ms service time, roughly 40 requests per
  second, so three replicas absorb about 120 requests per second.
- Escalate if the surge exceeds what 3 replicas can serve or persists long term.

## Contraindications
- Do not restart `model-server`; a restart removes capacity during the surge.
- Do not restart `redis`; it is healthy and a restart drops all features.
- Do not roll back the model; the version has not changed.

## Verification
- Request p99 falls below 2.0 s for two consecutive polls while the request rate
  remains elevated.

## Related Alerts
- ServingLatencyHigh
- ThroughputDegradation
