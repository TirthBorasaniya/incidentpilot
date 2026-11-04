"""Tests for the Kubernetes sandbox manifests: RBAC, rule parity with Compose, pinned versions,
and the links between manifests and the code that depends on them."""

import json
import re
from pathlib import Path

import pytest
import yaml

from incidentpilot.common.config import load_config
from incidentpilot.retrieval.runbooks import load_runbooks
from incidentpilot.tools.templates import known_alert_names
from incidentpilot.tools.validation import LOG_SERVICES_PER_PROFILE
from sandbox.fault_injector import k8s_backend

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
K8S_DIR = REPO_ROOT / "sandbox" / "k8s"
CONFIG_FILES_LIST = ["kind-config.yaml", "kube-prometheus-stack-values.yaml", "kustomization.yaml"]


def load_all() -> list[dict]:
    """Every Kubernetes object in the sandbox manifests."""
    objects_list: list[dict] = []
    for path in sorted(K8S_DIR.glob("*.yaml")):
        if path.name in CONFIG_FILES_LIST:
            continue
        objects_list.extend(item for item in yaml.safe_load_all(path.read_text()) if item)
    return objects_list


def objects_of(kind: str) -> list[dict]:
    return [item for item in load_all() if item["kind"] == kind]


def named(kind: str, name: str) -> dict:
    return next(item for item in objects_of(kind) if item["metadata"]["name"] == name)


def pod_specs() -> list[tuple[str, dict]]:
    """`(workload name, pod template)` for every Deployment and CronJob."""
    found_list = [
        (item["metadata"]["name"], item["spec"]["template"]) for item in objects_of("Deployment")
    ]
    found_list += [
        (item["metadata"]["name"], item["spec"]["jobTemplate"]["spec"]["template"])
        for item in objects_of("CronJob")
    ]
    return found_list


# ============= Structure =============


def test_every_manifest_is_listed_in_the_kustomization_and_exists():
    """Nothing is applied that is not committed, and no manifest is left out."""
    listed = set(yaml.safe_load((K8S_DIR / "kustomization.yaml").read_text())["resources"])
    present = {path.name for path in K8S_DIR.glob("*.yaml")} - set(CONFIG_FILES_LIST)

    assert listed == present


def test_every_namespaced_object_is_in_the_sandbox_namespace():
    """The sandbox lives in one namespace; nothing is cluster-scoped except the namespace."""
    for item in load_all():
        if item["kind"] == "Namespace":
            assert item["metadata"]["name"] == "sandbox"
        else:
            assert item["metadata"]["namespace"] == "sandbox", item["metadata"]["name"]


def test_images_are_pinned_to_explicit_tags():
    """No `latest` and no untagged image; local images carry the `local` tag."""
    images_list = [
        container["image"]
        for _, template in pod_specs()
        for container in template["spec"]["containers"]
    ]
    assert images_list
    for image in images_list:
        assert ":" in image and not image.endswith(":latest"), image


def test_workload_labels_selectors_and_services_agree():
    """Each Deployment selects its own pods, and each Service selects the same label."""
    for item in objects_of("Deployment"):
        selector = item["spec"]["selector"]["matchLabels"]
        assert item["spec"]["template"]["metadata"]["labels"] == selector
    deployment_apps = {
        item["spec"]["selector"]["matchLabels"]["app"] for item in objects_of("Deployment")
    }
    for service in objects_of("Service"):
        assert service["spec"]["selector"]["app"] in deployment_apps


def test_every_log_service_has_a_workload_the_reader_can_find():
    """The reader lists pods by `app=<service>`, so every allowlisted service needs that label."""
    labelled = {template["metadata"]["labels"]["app"] for _, template in pod_specs()}

    assert set(LOG_SERVICES_PER_PROFILE["kubernetes"]) <= labelled


def test_executor_targets_exist_as_workloads():
    """The Deployment and CronJob names in the executor config are real objects."""
    config_dict = load_config("executor.yaml")["kubernetes"]
    deployments = {item["metadata"]["name"] for item in objects_of("Deployment")}

    assert set(config_dict["deployments"].values()) <= deployments
    assert config_dict["retrain_cronjob"] in {
        item["metadata"]["name"] for item in objects_of("CronJob")
    }
    assert config_dict["namespace"] == "sandbox"


def test_toxiproxy_config_matches_the_one_compose_mounts():
    """The ConfigMap duplicates sandbox/toxiproxy.json and must not drift from it."""
    embedded = json.loads(named("ConfigMap", "toxiproxy-config")["data"]["toxiproxy.json"])
    compose = json.loads((REPO_ROOT / "sandbox" / "toxiproxy.json").read_text())

    assert embedded == compose


def test_healthy_values_match_what_the_injector_restores():
    """F9 and F10 restore constants that must equal the manifest's healthy configuration."""
    worker = named("Deployment", "feature-worker")["spec"]["template"]["spec"]["containers"][0]
    server = named("Deployment", "model-server")["spec"]["template"]["spec"]["containers"][0]
    env_dict = {item["name"]: item["value"] for item in worker["env"]}

    assert env_dict[k8s_backend.REFRESH_ENV_NAME] == k8s_backend.HEALTHY_REFRESH_INTERVAL
    assert server["resources"]["limits"]["memory"] == k8s_backend.HEALTHY_MEMORY_LIMIT
    assert server["resources"]["requests"]["memory"] == k8s_backend.HEALTHY_MEMORY_REQUEST


def test_the_f10_limit_range_is_below_the_healthy_limit():
    """Every F10 magnitude lowers the limit; none raises it."""
    magnitude = load_config("eval/faults.yaml")["faults"]["F10"]["magnitude"]
    healthy_mib = int(k8s_backend.HEALTHY_MEMORY_LIMIT.removesuffix("Mi"))

    assert magnitude["max"] < healthy_mib


# ============= RBAC =============


def rules_of(role_name: str) -> list[dict]:
    return named("Role", role_name)["rules"]


def test_the_agent_role_is_namespaced_and_holds_exactly_the_specified_verbs():
    """get, list and patch on Deployments, their scale and CronJobs, and get on pod logs."""
    rules = rules_of("incidentpilot-agent")
    by_resource = {
        (rule["apiGroups"][0], resource): set(rule["verbs"])
        for rule in rules
        for resource in rule["resources"]
    }

    assert by_resource == {
        ("apps", "deployments"): {"get", "list", "patch"},
        ("apps", "deployments/scale"): {"get", "list", "patch"},
        ("batch", "cronjobs"): {"get", "list", "patch"},
        ("", "pods/log"): {"get"},
        ("", "pods"): {"get", "list"},
    }


def test_the_agent_has_no_delete_no_secrets_and_nothing_cluster_wide():
    """The RBAC story: no delete verb, no Secrets, no wildcard, no ClusterRole anywhere."""
    for rule in rules_of("incidentpilot-agent"):
        assert "delete" not in rule["verbs"] and "*" not in rule["verbs"]
        assert "secrets" not in rule["resources"] and "*" not in rule["resources"]
        assert "pods/exec" not in rule["resources"]
    assert objects_of("ClusterRole") == [] and objects_of("ClusterRoleBinding") == []
    binding = named("RoleBinding", "incidentpilot-agent")
    assert binding["roleRef"]["kind"] == "Role"
    assert [subject["name"] for subject in binding["subjects"]] == ["incidentpilot-agent"]


def test_the_injector_account_is_separate_and_not_used_by_the_executor():
    """The injector may delete pods; the account the executor runs under may not."""
    injector_verbs = {verb for rule in rules_of("fault-injector") for verb in rule["verbs"]}
    executor = named("Deployment", "executor")["spec"]["template"]["spec"]
    injector = named("Deployment", "fault-injector")["spec"]["template"]["spec"]

    assert "delete" in injector_verbs
    assert executor["serviceAccountName"] == "incidentpilot-agent"
    assert injector["serviceAccountName"] == "fault-injector"
    assert "secrets" not in {r for rule in rules_of("fault-injector") for r in rule["resources"]}


def test_rbac_covers_every_call_the_kubernetes_backends_make():
    """Each API method used by the executor and log reader is allowed by the agent role."""
    allowed = {
        (rule["apiGroups"][0], resource, verb)
        for rule in rules_of("incidentpilot-agent")
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    used = {
        ("apps", "deployments", "patch"),
        ("apps", "deployments/scale", "patch"),
        ("batch", "cronjobs", "patch"),
        ("", "pods", "list"),
        ("", "pods/log", "get"),
    }

    assert used <= allowed


# ============= Rules =============


def compose_rules() -> dict[str, dict]:
    groups = yaml.safe_load((REPO_ROOT / "sandbox/prometheus/alert_rules.yml").read_text())[
        "groups"
    ]
    return {rule["alert"]: rule for group in groups for rule in group["rules"] if "alert" in rule}


def k8s_rules() -> dict[str, dict]:
    groups = named("PrometheusRule", "sandbox-alerts")["spec"]["groups"]
    return {rule["alert"]: rule for group in groups for rule in group["rules"] if "alert" in rule}


def normalize(expr: str) -> str:
    return " ".join(expr.split())


def test_shared_rules_are_identical_to_compose_except_service_down():
    """The same rule text fires on both targets, so one agent reads the same alerts."""
    compose, kubernetes = compose_rules(), k8s_rules()

    assert set(compose) <= set(kubernetes)
    for name, rule in compose.items():
        if name == "ServiceDown":
            continue
        assert normalize(kubernetes[name]["expr"]) == normalize(rule["expr"]), name
        assert kubernetes[name]["for"] == rule["for"], name
        assert kubernetes[name]["labels"] == rule["labels"], name


def test_the_three_kubernetes_rules_exist_with_their_conditions():
    """PodCrashLooping, PodOOMKilled and DeploymentReplicasMismatch read kube-state-metrics."""
    kubernetes = k8s_rules()

    assert {"PodCrashLooping", "PodOOMKilled", "DeploymentReplicasMismatch"} <= set(kubernetes)
    crash = normalize(kubernetes["PodCrashLooping"]["expr"])
    assert "kube_pod_container_status_restarts_total" in crash and "[10m]) > 3" in crash
    assert 'reason="OOMKilled"' in kubernetes["PodOOMKilled"]["expr"]
    mismatch = kubernetes["DeploymentReplicasMismatch"]["expr"]
    assert "kube_deployment_status_replicas_available" in mismatch
    assert "kube_deployment_spec_replicas" in mismatch
    for rule in kubernetes.values():
        assert re.fullmatch(r"\d+s", rule["for"]) and int(rule["for"][:-1]) <= 30


def test_kubernetes_alerts_carry_a_service_label_the_agent_accepts():
    """Pod and Deployment alerts derive `service` from the workload name."""
    kubernetes = k8s_rules()

    for name in ("PodCrashLooping", "PodOOMKilled", "DeploymentReplicasMismatch"):
        assert '"service"' in kubernetes[name]["expr"], name
    allowed = set(load_config("allowlists.yaml")["alert_services"]["kubernetes"])
    assert {"model-server", "feature-worker"} <= allowed


def test_service_down_survives_a_deployment_scaled_to_zero():
    """Without targets `up` cannot fire, so the rule also reads the available replica count."""
    expr = k8s_rules()["ServiceDown"]["expr"]

    assert "redis_up" in expr and "kube_deployment_status_replicas_available" in expr
    assert "up{" not in expr.replace("redis_up{", "")


def test_the_paused_metric_is_recorded_from_the_cronjob_suspend_flag():
    """The retraining alert and runbook query keep working when the CronJob is suspended."""
    groups = named("PrometheusRule", "sandbox-alerts")["spec"]["groups"]
    recorded = {
        rule["record"]: rule["expr"]
        for group in groups
        for rule in group["rules"]
        if "record" in rule
    }

    assert "kube_cronjob_spec_suspend" in recorded["sandbox_retrain_paused"]
    assert 'cronjob="retrain-job"' in recorded["sandbox_retrain_paused"]


def test_every_alert_has_an_evidence_plan_and_a_runbook():
    """An alert the agent cannot investigate or look up would be a dead end."""
    runbook_alerts = {
        alert for runbook in load_runbooks().values() for alert in runbook.alerts_list
    }

    for name in k8s_rules():
        assert name in known_alert_names(), name
    # the low-severity distractor is advisory and deliberately has no runbook
    for name in set(k8s_rules()) - {"DriftMonitorStale"}:
        assert name in runbook_alerts, name


# ============= Monitoring =============


def test_service_monitors_label_every_target_and_match_a_service_port():
    """Each monitor sets the `service` label and names a port its Service exposes."""
    ports_by_app = {
        service["spec"]["selector"]["app"]: {port["name"] for port in service["spec"]["ports"]}
        for service in objects_of("Service")
    }
    for monitor in objects_of("ServiceMonitor"):
        app = monitor["spec"]["selector"]["matchLabels"]["app"]
        endpoint = monitor["spec"]["endpoints"][0]
        assert endpoint["port"] in ports_by_app[app], app
        if app == "pushgateway":
            assert endpoint["honorLabels"] is True and "relabelings" not in endpoint
        else:
            [relabel] = endpoint["relabelings"]
            assert relabel["targetLabel"] == "service" and relabel["replacement"]


def test_chart_values_enable_the_admin_api_and_pin_the_replay_image():
    """Snapshots need the admin API, and the live image must match the replay image."""
    values = yaml.safe_load((K8S_DIR / "kube-prometheus-stack-values.yaml").read_text())
    spec = values["prometheus"]["prometheusSpec"]
    replay_image = load_config("replay.yaml")["prometheus_image"]
    versions = dict(
        line.split("=", 1)
        for line in (K8S_DIR / "versions.env").read_text().splitlines()
        if line and not line.startswith("#")
    )

    assert spec["enableAdminAPI"] is True and spec["scrapeInterval"] == "5s"
    assert spec["image"]["tag"] == versions["PROMETHEUS_IMAGE_TAG"]
    assert replay_image == f"prom/prometheus:{spec['image']['tag']}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", versions["KPS_CHART_VERSION"])


def test_alertmanager_sends_the_bearer_secret_from_a_mounted_secret():
    """The webhook secret is a mounted file, never a value in the chart values."""
    values = yaml.safe_load((K8S_DIR / "kube-prometheus-stack-values.yaml").read_text())
    alertmanager = values["alertmanager"]
    [receiver] = alertmanager["config"]["receivers"]
    [webhook] = receiver["webhook_configs"]
    authorization = webhook["http_config"]["authorization"]

    assert webhook["url"].endswith("/webhook/alert")
    assert authorization["type"] == "Bearer"
    assert authorization["credentials_file"] == "/etc/alertmanager/secrets/webhook-token/token"
    assert "webhook-token" in alertmanager["alertmanagerSpec"]["secrets"]
    assert "credentials:" not in (K8S_DIR / "kube-prometheus-stack-values.yaml").read_text()


def test_published_ports_are_loopback_only_and_match_the_services():
    """Every kind port mapping binds 127.0.0.1 and lands on a NodePort that exists."""
    kind = yaml.safe_load((K8S_DIR / "kind-config.yaml").read_text())
    mappings = kind["nodes"][0]["extraPortMappings"]
    node_ports = {
        port["nodePort"]
        for service in objects_of("Service")
        for port in service["spec"]["ports"]
        if "nodePort" in port
    }
    values = yaml.safe_load((K8S_DIR / "kube-prometheus-stack-values.yaml").read_text())
    node_ports |= {
        values["prometheus"]["service"]["nodePort"],
        values["alertmanager"]["service"]["nodePort"],
    }

    assert all(mapping["listenAddress"] == "127.0.0.1" for mapping in mappings)
    assert {mapping["containerPort"] for mapping in mappings} == node_ports


# ============= Scripts =============


def test_the_up_script_handles_secrets_safely_and_checks_for_other_stacks():
    """Tokens come from the environment, never reach a command line or the output."""
    script = (REPO_ROOT / "scripts" / "k8s_sandbox_up.sh").read_text()

    assert "set -euo pipefail" in script
    assert "docker ps" in script and "kind get clusters" in script
    assert "--from-literal" not in script and "--from-env-file=<(printf" in script
    assert 'echo "$token"' not in script and 'echo "$TOKEN"' not in script
    assert "umask 077" in script
    pinned = (K8S_DIR / "versions.env").read_text()
    assert "KIND_NODE_IMAGE" in pinned and '--version "$KPS_CHART_VERSION"' in script


# ============= Evaluation wiring =============


def test_kubernetes_evaluation_covers_forty_heldout_incidents_across_ten_faults():
    """The plan holds four held-out incidents for each of F1 to F10, and the runs target it."""
    plan = load_config("eval/plan.yaml")["backends"]["kubernetes"]

    assert plan["faults"] == [f"F{number}" for number in range(1, 11)]
    assert plan["heldout_per_fault"] * len(plan["faults"]) == 40
    assert load_config("eval/e2_kubernetes.yaml")["backend"] == "kubernetes"
    assert "kubernetes" in load_config("eval/e1.yaml")["backends"]


def test_only_f9_and_f10_are_kubernetes_only_in_the_catalog():
    """F1 to F8 run on both backends; F9 and F10 exist only on the cluster."""
    faults = load_config("eval/faults.yaml")["faults"]

    assert all("kubernetes" in faults[f"F{number}"]["backends"] for number in range(1, 11))
    assert faults["F9"]["backends"] == ["kubernetes"] and faults["F10"]["backends"] == [
        "kubernetes"
    ]
    assert all("compose" in faults[f"F{number}"]["backends"] for number in range(1, 9))


def test_make_targets_exist_for_the_kubernetes_sandbox():
    """The Kubernetes sandbox is reachable through make, as specified."""
    makefile = (REPO_ROOT / "Makefile").read_text()

    for target in ("k8s-sandbox-up", "k8s-sandbox-down", "k8s-check-faults", "k8s-record"):
        assert re.search(rf"^{target}:", makefile, re.MULTILINE), target
    assert "scripts/k8s_sandbox_up.sh" in makefile
