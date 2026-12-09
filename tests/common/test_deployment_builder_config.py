"""Checks on what the Kubernetes overlays deploy for builder versions (docs/plan-builder-versions.md): the builder App's
key reaches the API where the service reads it, the production config keeps builder versions off until it names a
builder repository and private entries' builds off until it names their route, and the sandbox overlay makes the place
the service's sandbox settings name, fenced as its Jobs' fence expects."""

import os
import posixpath
import subprocess
from pathlib import Path
from typing import Any

import pytest

from compose_api.config import Settings
from compose_api.environments.builder_tokens import BuilderRepository
from tests.common.test_deployment_auth0_config import (
    KUSTOMIZE,
    LOCAL_OVERLAY,
    PRODUCTION_ENV,
    _read_env,
    _render_overlay,
    _rendered_api_config,
)

BUILDER_KEYS = (
    "ENVIRONMENT_BUILDER_ROLE",
    "BUILDER_REPOSITORY",
    "BUILDER_REPOSITORY_ID",
    "BUILDER_REPOSITORY_OWNER_ID",
    "BUILDER_WORKFLOW_SHAS",
    "BUILDER_AUDIENCE",
    "BUILDER_APP_ID",
)


SANDBOX_OVERLAY = KUSTOMIZE / "overlays" / "compose-api-rke-sandbox"
PRODUCTION_OVERLAY = KUSTOMIZE / "overlays" / "compose-api-rke"
# Every address a sandbox Job must never reach: private, link-local (the metadata address), shared (CGNAT), loopback,
# and UConn Health's own block (UCHC-NET), which holds the HPC submit nodes on public addresses.
NEVER_REACHED = {
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "155.37.0.0/16",
}


def _of(documents: list[Any], kind: str) -> list[Any]:
    return [d for d in documents if d.get("kind") == kind]


def _api_pod(overlay: Path) -> Any:
    """The API Deployment's pod spec, as the overlay renders it."""
    documents: list[Any] = _render_overlay(overlay)
    [deployment] = [d for d in documents if d.get("kind") == "Deployment" and d["metadata"]["name"] == "api"]
    return deployment["spec"]["template"]["spec"]


def test_the_builder_apps_key_is_mounted_where_the_service_reads_it() -> None:
    """Both overlays mount the builder App's key, an optional Secret (a cluster without the App still starts), at the
    path `builder_app_key_file` names by default."""
    key_file = Settings.model_fields["builder_app_key_file"].default
    assert isinstance(key_file, str)
    for overlay in (KUSTOMIZE / "overlays" / "compose-api-rke", LOCAL_OVERLAY):
        pod = _api_pod(overlay)
        [volume] = [v for v in pod["volumes"] if v["name"] == "builder-app"]
        assert volume["secret"]["secretName"] == "builder-app"
        assert volume["secret"]["optional"] is True
        assert volume["secret"]["defaultMode"] == 0o400
        [container] = [c for c in pod["containers"] if c["name"] == "api"]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == "builder-app"]
        assert mount["readOnly"] is True
        assert [posixpath.join(mount["mountPath"], item["path"]) for item in volume["secret"]["items"]] == [key_file]


def test_the_production_config_names_every_builder_setting_and_keeps_builder_versions_off() -> None:
    values = _read_env(PRODUCTION_ENV)
    assert {key: values.get(key) for key in BUILDER_KEYS} == dict.fromkeys(BUILDER_KEYS, "")


@pytest.mark.parametrize("overlay", [KUSTOMIZE / "overlays" / "compose-api-rke", LOCAL_OVERLAY], ids=["rke", "local"])
def test_the_deployed_config_starts_the_service_with_builder_versions_off(
    overlay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API's environment as the overlay deploys it (its api-config ConfigMap) makes settings the service starts
    with, builder versions off: an empty BUILDER_WORKFLOW or BUILDER_APP_KEY_FILE, which differ from their defaults,
    would stop it starting."""
    for key, value in _rendered_api_config(_render_overlay(overlay)).items():
        monkeypatch.setenv(key, value)
    settings = Settings()
    assert BuilderRepository.of(settings) is None
    assert settings.environment_builder_role == ""
    assert settings.private_builder_route == "off"


def test_the_production_config_names_the_private_route_off() -> None:
    values = _read_env(PRODUCTION_ENV)
    assert (values.get("PRIVATE_BUILDER_ROUTE"), values.get("SANDBOX_FENCE_TARGETS")) == ("off", "")


def test_the_sandbox_overlay_makes_the_namespace_the_settings_name_and_it_enforces_restricted() -> None:
    documents: list[Any] = _render_overlay(SANDBOX_OVERLAY)
    [namespace] = _of(documents, "Namespace")
    assert namespace["metadata"]["name"] == Settings.model_fields["sandbox_k8s_namespace"].default
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    namespaced = [d for d in documents if d["kind"] not in {"Namespace", "PersistentVolume"}]
    assert {d["metadata"]["namespace"] for d in namespaced} == {namespace["metadata"]["name"]}
    [account] = _of(documents, "ServiceAccount")
    assert account["metadata"]["name"] == "default" and account["automountServiceAccountToken"] is False


def test_the_sandbox_reaches_only_dns_and_the_public_internet() -> None:
    """Every pod in the namespace: no ingress, and egress to the cluster's DNS and to every address but the cluster's,
    the node's, the metadata address and the campus. A rule added for one pod, or a range left out, turns this red."""
    policies = {p["metadata"]["name"]: p["spec"] for p in _of(_render_overlay(SANDBOX_OVERLAY), "NetworkPolicy")}
    assert all(spec["podSelector"] == {} for spec in policies.values())
    assert not any(spec.get("ingress") for spec in policies.values())
    assert policies["sandbox-default-deny"]["policyTypes"] == ["Ingress", "Egress"]
    rules = [rule for spec in policies.values() for rule in spec.get("egress", [])]
    dns, internet = rules
    [kube_dns] = dns["to"]
    assert kube_dns["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "kube-system"}
    assert {(p["protocol"], p["port"]) for p in dns["ports"]} == {("UDP", 53), ("TCP", 53)}
    [block] = internet["to"]
    assert block["ipBlock"]["cidr"] == "0.0.0.0/0" and set(block["ipBlock"]["except"]) == NEVER_REACHED
    assert "ports" not in internet


def test_the_apis_account_may_run_sandbox_jobs_and_nothing_more() -> None:
    documents = _render_overlay(SANDBOX_OVERLAY)
    [binding] = _of(documents, "RoleBinding")
    [role] = _of(documents, "Role")
    pod = _api_pod(PRODUCTION_OVERLAY)
    [api] = [d for d in _of(_render_overlay(PRODUCTION_OVERLAY), "Deployment") if d["metadata"]["name"] == "api"]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": pod["serviceAccountName"], "namespace": api["metadata"]["namespace"]}
    ]
    assert binding["roleRef"]["name"] == role["metadata"]["name"]
    granted = {(resource, verb) for rule in role["rules"] for resource in rule["resources"] for verb in rule["verbs"]}
    assert ("secrets", "get") not in granted and ("secrets", "list") not in granted  # it makes a Job's, never reads
    assert not any(verb in {"update", "patch", "*"} for _, verb in granted)


def test_the_sandbox_reaches_only_the_images_folder_its_jobs_place_into() -> None:
    """The claim the settings name, bound to a volume of the images folder alone, where the service's own builds put
    an image (SIMULATION_STORE_BASE_PATH/NAMESPACE/images); and the passwd entry its containers run as, the sandbox's
    own user."""
    documents = _render_overlay(SANDBOX_OVERLAY)
    shared = _read_env(KUSTOMIZE / "config" / "compose-api-rke" / "shared.env")
    api = _read_env(PRODUCTION_ENV)
    [claim] = _of(documents, "PersistentVolumeClaim")
    [volume] = _of(documents, "PersistentVolume")
    assert claim["metadata"]["name"] == Settings.model_fields["sandbox_images_claim"].default
    assert claim["spec"]["volumeName"] == volume["metadata"]["name"]
    assert volume["spec"]["claimRef"] == {
        "namespace": claim["metadata"]["namespace"],
        "name": claim["metadata"]["name"],
    }
    images = posixpath.join(shared["SIMULATION_STORE_BASE_PATH"], shared["NAMESPACE"], "images")
    assert volume["spec"]["nfs"]["path"] == images
    [passwd] = _of(documents, "ConfigMap")
    assert passwd["metadata"]["name"] == Settings.model_fields["sandbox_passwd_configmap"].default
    uid, gid = (Settings.model_fields[f"sandbox_run_as_{k}"].default for k in ("uid", "gid"))
    assert any(f":x:{uid}:{gid}:" in line for line in passwd["data"]["passwd"].splitlines())
    assert f":x:{gid}:" in passwd["data"]["group"]
    # never the service user, who owns every version's image
    assert {str(uid), str(gid)}.isdisjoint({api["BUILD_K8S_RUN_AS_UID"], api["BUILD_K8S_RUN_AS_GID"]})


def test_the_production_config_starts_a_sandbox_once_it_names_its_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turning it on is two values: the route and the fence's targets; every other sandbox setting the overlay
    already matches by default."""
    for key, value in _rendered_api_config(_render_overlay(PRODUCTION_OVERLAY)).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PRIVATE_BUILDER_ROUTE", "sandbox")
    monkeypatch.setenv("SANDBOX_FENCE_TARGETS", "api.compose-api-rke.svc:8000,haproxy-ssh.compose-api-rke.svc:22")
    settings = Settings()
    assert settings.private_builder_route == "sandbox"
    assert settings.sandbox_k8s_namespace != settings.build_k8s_namespace


def test_the_sealing_script_makes_only_the_two_app_secrets(tmp_path: Path) -> None:
    """A misspelled name would seal a Secret no volume mounts; the script refuses it before anything is sealed."""
    script = KUSTOMIZE / "scripts" / "sealed_secret_github_app.sh"
    marker = tmp_path / "sealed"
    for tool in ("kubectl", "kubeseal"):
        stub = tmp_path / tool
        stub.write_text(f"#!/bin/sh\ntouch {marker}\n")
        stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603
        ["bash", str(script), "--name", "builder_app", "compose-api-rke", "key.pem"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
    )
    assert result.returncode == 1
    assert "Unknown secret name: builder_app" in result.stdout
    assert not marker.exists(), "kubectl or kubeseal ran before the name was refused"


def test_the_sandbox_runs_four_builds_at_once_at_the_services_sizes() -> None:
    """Falsified if the quota admits a fifth build (the cluster is shared), or fewer than four, at the service's
    default sizes: a pod counts its largest init container (install and assemble take the sandbox's sizes)."""
    from kubernetes.utils import parse_quantity as untyped

    def parse_quantity(value: str) -> Any:
        return untyped(value)  # type: ignore[no-untyped-call]

    [quota] = _of(_render_overlay(SANDBOX_OVERLAY), "ResourceQuota")
    hard = quota["spec"]["hard"]
    assert int(hard["pods"]) == 4
    per_build = {
        "cpu": Settings.model_fields["sandbox_cpu"].default,
        "memory": Settings.model_fields["sandbox_memory"].default,
        "ephemeral-storage": Settings.model_fields["sandbox_ephemeral_storage"].default,
    }
    for resource, size in per_build.items():
        for kind in ("requests", "limits"):
            allowed = parse_quantity(hard[f"{kind}.{resource}"])
            assert 4 * parse_quantity(size) <= allowed < 5 * parse_quantity(size), (kind, resource)
