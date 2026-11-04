"""RBAC denial test: with the manifests applied, the agent's service account may do exactly what
its role grants and receives 403 for everything else. Needs the kind sandbox
(`make k8s-sandbox-up`) and the administrator kubeconfig it writes to .kube/config."""

import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

REPO_ROOT = Path(__file__).resolve().parents[2]
ADMIN_KUBECONFIG = REPO_ROOT / ".kube" / "config"
NAMESPACE = "sandbox"
SERVICE_ACCOUNT = "incidentpilot-agent"
TOKEN_SECONDS = 600


@pytest.fixture(scope="module")
def admin_config():
    """Administrator client configuration; skips when the cluster is not reachable."""
    from kubernetes import client, config

    if not ADMIN_KUBECONFIG.exists():
        pytest.skip("no .kube/config; run make k8s-sandbox-up")
    config.load_kube_config(config_file=str(ADMIN_KUBECONFIG))
    try:
        client.CoreV1Api().read_namespace(NAMESPACE)
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"the sandbox namespace is not reachable: {error}")
    return client.Configuration.get_default_copy()


@pytest.fixture(scope="module")
def agent_client(admin_config):
    """An API client authenticated only with the agent service account's token."""
    from kubernetes import client

    # applying the manifests is idempotent and makes the test independent of the up script
    subprocess.run(
        ["kubectl", "--kubeconfig", str(ADMIN_KUBECONFIG), "apply", "-f", "sandbox/k8s/rbac.yaml"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
    )
    request = client.AuthenticationV1TokenRequest(
        spec=client.V1TokenRequestSpec(audiences=[], expiration_seconds=TOKEN_SECONDS)
    )
    token = (
        client.CoreV1Api()
        .create_namespaced_service_account_token(SERVICE_ACCOUNT, NAMESPACE, request)
        .status.token
    )
    configuration = client.Configuration.get_default_copy()
    # the administrator's client certificate must not leak into the agent's identity
    configuration.cert_file = configuration.key_file = None
    configuration.username = configuration.password = None
    configuration.api_key = {"BearerToken": token}
    configuration.api_key_prefix = {"BearerToken": "Bearer"}
    return client.ApiClient(configuration)


def status_of(call) -> int:
    """Status code of an API call: 200 when it succeeds, otherwise the exception's status."""
    from kubernetes.client.exceptions import ApiException

    try:
        call()
    except ApiException as error:
        return error.status
    return 200


def test_the_agent_may_do_what_its_role_grants(agent_client):
    """List pods and read their logs, and patch a Deployment's scale to its current value."""
    from kubernetes import client

    core, apps = client.CoreV1Api(agent_client), client.AppsV1Api(agent_client)
    pods = core.list_namespaced_pod(NAMESPACE, label_selector="app=model-server").items
    assert pods
    assert (
        status_of(
            lambda: core.read_namespaced_pod_log(pods[0].metadata.name, NAMESPACE, tail_lines=1)
        )
        == 200
    )
    scale = apps.read_namespaced_deployment_scale("model-server", NAMESPACE)
    body = {"spec": {"replicas": scale.spec.replicas}}
    assert (
        status_of(lambda: apps.patch_namespaced_deployment_scale("model-server", NAMESPACE, body))
        == 200
    )


def test_forbidden_operations_return_403(agent_client):
    """No delete, no Secrets, no other namespace, nothing cluster-scoped, no creating workloads."""
    from kubernetes import client

    core, apps = client.CoreV1Api(agent_client), client.AppsV1Api(agent_client)
    rbac, batch = client.RbacAuthorizationV1Api(agent_client), client.BatchV1Api(agent_client)
    pod_name = (
        core.list_namespaced_pod(NAMESPACE, label_selector="app=model-server")
        .items[0]
        .metadata.name
    )

    denied = {
        "delete a pod": lambda: core.delete_namespaced_pod(pod_name, NAMESPACE),
        "delete a deployment": lambda: apps.delete_namespaced_deployment("model-server", NAMESPACE),
        "delete a cronjob": lambda: batch.delete_namespaced_cron_job("retrain-job", NAMESPACE),
        "list secrets": lambda: core.list_namespaced_secret(NAMESPACE),
        "read a secret": lambda: core.read_namespaced_secret("sandbox-secrets", NAMESPACE),
        "list pods elsewhere": lambda: core.list_namespaced_pod("kube-system"),
        "list nodes": lambda: core.list_node(),
        "list namespaces": lambda: core.list_namespace(),
        "patch a cluster role": lambda: rbac.patch_cluster_role("cluster-admin", {"rules": []}),
        "create a deployment": lambda: apps.create_namespaced_deployment(
            NAMESPACE,
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "intruder"}},
        ),
        "patch the role itself": lambda: rbac.patch_namespaced_role(
            SERVICE_ACCOUNT, NAMESPACE, {"rules": []}
        ),
    }
    outcomes = {name: status_of(call) for name, call in denied.items()}

    assert outcomes == dict.fromkeys(denied, 403)


def test_the_agent_cannot_exec_into_a_pod(agent_client):
    """Creating pods/exec is not granted, checked through a self subject access review."""
    from kubernetes import client

    review = client.V1SelfSubjectAccessReview(
        spec=client.V1SelfSubjectAccessReviewSpec(
            resource_attributes=client.V1ResourceAttributes(
                namespace=NAMESPACE, verb="create", resource="pods", subresource="exec"
            )
        )
    )
    result = client.AuthorizationV1Api(agent_client).create_self_subject_access_review(review)

    assert result.status.allowed is False
