---
id: memory-leak
alerts: [MemoryPressure]
root_cause_category: resource_leak
allowed_actions:
  - action: restart_service
    params: {service: model-server}
  - action: escalate
verification_query: 'max by (service) (sandbox_container_memory_usage_bytes / sandbox_container_memory_limit_bytes) > 0.9'
---

# Model Server Memory Leak

## Symptoms
- MemoryPressure fires for `model-server`: container memory above 90 percent of its
  limit for 2 minutes.
- Memory rises steadily and roughly linearly with requests served, and never returns
  to its baseline.
- Traffic is unchanged at about 10 requests per second.
- Latency and error rate are usually normal until the limit is reached.

## Common Causes
- Per-request objects retained in a process-level structure, such as an unbounded
  cache or list.
- In the sandbox, the leak is enabled through the model-server admin endpoint or at
  startup, logged as "memory leak enabled at startup".

## Diagnostic Steps
1. Compute the memory ratio:
   `max by (service) (sandbox_container_memory_usage_bytes / sandbox_container_memory_limit_bytes)`.
2. Check the trend: `deriv(sandbox_container_memory_usage_bytes{service="model-server"}[10m])`
   is positive and steady.
3. Check retained leak memory: `sandbox_leak_retained_bytes` grows over time.
   This is the distinguishing signal against a normal working set.
4. Rule out a traffic increase: `sum(rate(sandbox_requests_total[1m]))` and
   `sandbox_traffic_target_rps` are unchanged.
5. Rule out a deploy: `changes(sandbox_model_version[30m]) == 0`.
6. In model-server logs, search for "memory leak enabled at startup".

## Recommended Actions
- restart_service with `service: model-server`. The restart frees the leaked memory
  and is a mitigation only; memory will grow again while the leak exists.
- Escalate to the model-server owner for a code fix, including the memory growth
  rate and the value of `sandbox_leak_retained_bytes`.

## Contraindications
- Do not scale `model-server`; every replica leaks at the same rate.
- Do not roll back the model; the leak is in the server process, not in the model.
- Do not restart `redis`; Redis memory is not the problem.

## Verification
- The memory ratio falls below 0.9 for two consecutive polls after the restart, and
  `sandbox_leak_retained_bytes` resets.

## Related Alerts
- MemoryPressure
- PodOOMKilled (on Kubernetes, if the limit is reached)
