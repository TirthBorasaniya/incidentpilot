---
id: oom-killed
alerts: [PodOOMKilled]
root_cause_category: resource_limit
allowed_actions:
  - action: restart_service
    params: {service: model-server}
  - action: escalate
verification_query: 'increase(kube_pod_container_status_restarts_total{namespace="sandbox", container="model-server"}[2m]) > 0'
---

# Model Server Pod OOM Killed

## Symptoms
- PodOOMKilled fires in namespace `sandbox`: the `model-server` container was last
  terminated with reason `OOMKilled`.
- The container restarts repeatedly as memory reaches the limit.
- Requests fail or time out during each restart.

## Common Causes
- The container memory limit is lower than the model-server working set.
- A memory leak pushes usage past the limit; a low limit makes the kill happen sooner.

## Diagnostic Steps
1. Confirm the reason:
   `kube_pod_container_status_last_terminated_reason{namespace="sandbox", container="model-server", reason="OOMKilled"} == 1`.
   A crash loop from configuration shows `Error` instead.
2. Count recent restarts:
   `increase(kube_pod_container_status_restarts_total{namespace="sandbox", container="model-server"}[10m])`.
3. Compare memory with the limit:
   `sandbox_container_memory_usage_bytes{service="model-server"}` against
   `sandbox_container_memory_limit_bytes{service="model-server"}`. A limit below the
   normal working set identifies a resource_limit fault.
4. Check for a leak: `sandbox_leak_retained_bytes` growing, and the model-server log
   event "memory leak enabled at startup".
5. Check availability: `kube_deployment_status_replicas_available` against
   `kube_deployment_spec_replicas` for `model-server`.

## Recommended Actions
- restart_service with `service: model-server`. A rolling restart restores service
  temporarily and clears leaked memory.
- Escalate to the platform owner to raise the memory limit above the working set,
  stating the current limit and the observed peak usage. If a leak is present,
  also escalate for a code fix.

## Contraindications
- Do not scale `model-server` as the fix; each replica has the same limit and is
  killed the same way.
- Do not roll back the model; the model version is not the cause.
- Do not restart `redis`; it is unaffected.

## Verification
- No new restarts appear for `model-server` in the verification window, the
  `OOMKilled` reason does not recur, and available replicas equal desired.

## Related Alerts
- PodOOMKilled
- MemoryPressure
- PodCrashLooping
