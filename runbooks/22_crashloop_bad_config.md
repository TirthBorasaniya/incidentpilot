---
id: crashloop-bad-config
alerts: [PodCrashLooping]
root_cause_category: bad_config
allowed_actions:
  - action: escalate
verification_query: 'increase(kube_pod_container_status_restarts_total{namespace="sandbox"}[10m]) > 3'
---

# Pod Crash Loop from Invalid Configuration

## Symptoms
- PodCrashLooping fires in namespace `sandbox`: a container restarted more than 3
  times in 10 minutes.
- The pod shows waiting reason `CrashLoopBackOff`.
- The container exits seconds after start, before serving or refreshing anything.
- Typically affects `feature-worker` after an environment change; FeatureStalenessHigh
  may follow as a symptom.

## Common Causes
- An invalid environment value patched into the Deployment, for example a
  non-numeric or non-positive `REFRESH_INTERVAL_SECONDS` for feature-worker.
- A missing required variable or malformed config file.

## Diagnostic Steps
1. Count restarts: `increase(kube_pod_container_status_restarts_total{namespace="sandbox"}[10m])`.
2. Confirm the backoff state:
   `kube_pod_container_status_waiting_reason{namespace="sandbox", reason="CrashLoopBackOff"} == 1`.
3. Check the last termination reason:
   `kube_pod_container_status_last_terminated_reason{namespace="sandbox"}`. A config
   fault shows `Error` (non-zero exit), not `OOMKilled`.
4. Read the container logs for the event "invalid configuration, exiting". It names
   the variable, such as `REFRESH_INTERVAL_SECONDS`, and the invalid value it received.
5. Compare `kube_deployment_status_replicas_available` with `kube_deployment_spec_replicas`
   to see how many replicas are affected.

## Recommended Actions
- Escalate to the service owner. Name the failing variable and its invalid value,
  quoted from the "invalid configuration, exiting" event, and the restart count.
- A human must correct the Deployment environment; the agent has no action that
  edits configuration.

## Contraindications
- Do not restart the Deployment. A rolling restart starts new pods with the same
  invalid configuration, and they crash in the same way.
- Do not scale the Deployment; additional pods also crash loop.
- Do not restart `redis` or `model-server`; they are not the failing component.
- Do not roll back the model; the fault is in the pod environment.

## Verification
- After the configuration is corrected, restarts stop increasing, the
  `CrashLoopBackOff` waiting reason clears, and available replicas equal desired.

## Related Alerts
- PodCrashLooping
- DeploymentReplicasMismatch
- FeatureStalenessHigh
