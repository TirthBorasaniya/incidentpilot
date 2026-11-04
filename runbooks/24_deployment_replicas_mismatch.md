---
id: deployment-replicas-mismatch
alerts: [DeploymentReplicasMismatch]
root_cause_category: unknown
allowed_actions:
  - action: escalate
verification_query: 'kube_deployment_status_replicas_available{namespace="sandbox"} != kube_deployment_spec_replicas{namespace="sandbox"}'
---

# Deployment Available Replicas Below Desired

## Symptoms
- DeploymentReplicasMismatch fires in namespace `sandbox`: a Deployment has fewer
  available replicas than it asks for, and has for longer than a normal rollout takes.
- The alert's `service` label names the Deployment.

## Common Causes
- A rollout is in progress or stuck: new pods are not becoming ready.
- Pods are crash-looping or were OOM-killed, so they never stay available.
- A dependency is down, so readiness probes fail.
- A node problem or a missing image keeps pods from starting.

## Diagnostic Steps
1. Read the counts:
   `kube_deployment_status_replicas_available{namespace="sandbox"}` against
   `kube_deployment_spec_replicas{namespace="sandbox"}` for the named Deployment.
2. Separate a crash loop from a stuck start:
   `increase(kube_pod_container_status_restarts_total{namespace="sandbox"}[10m])` is
   positive when containers keep restarting. Check
   `kube_pod_container_status_last_terminated_reason` for `OOMKilled`.
3. Look for pods that never became ready:
   `kube_pod_status_phase{namespace="sandbox", phase="Pending"}` and
   `kube_pod_container_status_waiting_reason`.
4. Read the service logs for the Deployment. A configuration error appears as a
   repeated startup failure; a failing dependency appears as connection errors.
5. Check the dependencies on the path with `redis_up` and the reachability of the
   model server.

## Recommended Actions
- Escalate with the Deployment name, the desired and available counts, and what the
  restart counts and waiting reasons show. If the cause is a crash loop or an OOM
  kill, follow the runbook for that alert instead.

## Contraindications
- Do not restart or scale the Deployment while a rollout is still in progress; a
  restart in the middle of one lengthens the gap.
- Do not scale a crash-looping Deployment up; every replica fails the same way.

## Verification
- Available replicas equal desired replicas for the named Deployment and stay equal
  for two consecutive polls.

## Related Alerts
- PodCrashLooping
- PodOOMKilled
- ServiceDown
