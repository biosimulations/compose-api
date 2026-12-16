"""The production deployment of artifact builds (docs/plan-builder-versions.md, step 6): the service user's passwd
ConfigMap, the two settings that name it and the fence and extract steps' image, and the NetworkPolicy that keeps the
conversion Jobs' pods offline, rendered into the rke overlay and nowhere else.

The uid and gid are read from the production config, never written here, so a change to the service user moves the
ConfigMap with it or fails this test. The artifact image is the overlay's own newTag for compose-api, so a release bump
that changes one and not the other fails this test. The policy selects the label the Job builder puts on its pods, and
only those pods carry it.
"""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from compose_api.config import REPO_ROOT
from compose_api.simulation.build_k8s import (
    ARTIFACT_NETWORK_LABEL,
    ARTIFACT_NETWORK_NONE,
    BuildSite,
    Inspection,
    artifact_job,
    build_job,
    inspection_job,
    lock_job,
    uv_lock_job,
)

KUSTOMIZE = Path(REPO_ROOT) / "kustomize"
RKE = KUSTOMIZE / "overlays" / "compose-api-rke"
LOCAL = KUSTOMIZE / "overlays" / "compose-api-local"
PRODUCTION_ENV = KUSTOMIZE / "config" / "compose-api-rke" / "api.env"
ACCOUNTS = "compose-api-accounts"
IMAGE = "ghcr.io/biosimulations/compose-api"


def _env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            values[key.strip()] = value
    return values


def _render(overlay: Path) -> list[dict[str, Any]]:
    kubectl = shutil.which("kubectl")
    if kubectl is None:
        pytest.fail("kubectl (kubectl kustomize) is required to render the overlays")
    result = subprocess.run(  # noqa: S603
        [kubectl, "kustomize", str(overlay)], check=True, capture_output=True, text=True
    )
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _named(documents: list[dict[str, Any]], kind: str, prefix: str) -> list[dict[str, Any]]:
    return [
        d for d in documents if d.get("kind") == kind and str(d.get("metadata", {}).get("name", "")).startswith(prefix)
    ]


def _api_config(documents: list[dict[str, Any]]) -> dict[str, str]:
    [config] = _named(documents, "ConfigMap", "api-config")
    return {str(k): str(v) for k, v in config["data"].items()}


def _image_tag(overlay: Path) -> str:
    kustomization = yaml.safe_load((overlay / "kustomization.yaml").read_text())
    [image] = [i for i in kustomization["images"] if i["name"] == IMAGE]
    return str(image["newTag"])


def test_the_rke_overlay_renders_the_passwd_entry_for_the_configured_service_user() -> None:
    env = _env(PRODUCTION_ENV)
    [accounts] = _named(_render(RKE), "ConfigMap", ACCOUNTS)
    assert accounts["metadata"]["name"] == ACCOUNTS
    line = accounts["data"]["passwd"].rstrip("\n")
    fields = line.split(":")
    assert fields[0] == "svc_compose", "the service user's name"
    assert fields[2] == env["BUILD_K8S_RUN_AS_UID"], "the passwd uid is the one the Jobs run as"
    assert fields[3] == env["BUILD_K8S_RUN_AS_GID"], "the passwd gid is the one the Jobs run as"


def test_the_rke_overlay_names_the_accounts_configmap_and_the_release_artifact_image() -> None:
    documents = _render(RKE)
    config = _api_config(documents)
    assert config["BUILD_K8S_ACCOUNTS_CONFIGMAP"] == ACCOUNTS
    assert len(_named(documents, "ConfigMap", ACCOUNTS)) == 1
    assert config["BUILD_K8S_ARTIFACT_IMAGE"] == f"{IMAGE}:{_image_tag(RKE)}", (
        "the fence and extract steps run the release the API runs: its tag is the overlay's own newTag for compose-api"
    )


def test_the_local_overlay_renders_neither_the_configmap_nor_the_artifact_settings() -> None:
    documents = _render(LOCAL)
    assert _named(documents, "ConfigMap", ACCOUNTS) == []
    config = _api_config(documents)
    assert config.get("BUILD_K8S_ARTIFACT_IMAGE", "") == ""
    assert config.get("BUILD_K8S_ACCOUNTS_CONFIGMAP", "") == ""
    assert _named(documents, "NetworkPolicy", "") == []


POLICY = "compose-api-artifact-jobs-no-network"
SITE = BuildSite(
    namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/projects/CRBM",
    pvc_sub_path="", run_as_uid=16997, run_as_gid=10000, supplemental_groups=(), timeout_seconds=600,
)  # fmt: skip


def _artifact_pod_labels() -> dict[str, str]:
    job: Any = artifact_job(
        "convert-x", SITE, staging=Path("/projects/CRBM/compose_api/prod/builder-artifacts/convert-x"), sha256="a" * 64,
        image_bytes=1, max_bytes=2, final=Path("/projects/CRBM/images/x.sif"), artifact_image=f"{IMAGE}:1",
        accounts_configmap=ACCOUNTS,
    )  # fmt: skip
    return dict(job.spec.template.metadata.labels)


def test_the_rke_overlay_renders_a_policy_that_selects_the_artifact_pods_and_allows_nothing() -> None:
    """Falsified if the rendered policy did not select the label the artifact Job's pod carries (the pod would have a
    network), or allowed anything in either direction (a rule would be listed, or a direction left ungoverned)."""
    [policy] = _named(_render(RKE), "NetworkPolicy", POLICY)
    spec = policy["spec"]
    selector = spec["podSelector"]["matchLabels"]
    assert selector == {ARTIFACT_NETWORK_LABEL: ARTIFACT_NETWORK_NONE}
    assert selector.items() <= _artifact_pod_labels().items(), "the Job's pod carries exactly what the policy selects"
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"], "both directions are governed"
    assert "ingress" not in spec and "egress" not in spec, "and no rule opens either"
    assert "namespaceSelector" not in str(spec) and "matchExpressions" not in str(spec)


def test_only_the_artifact_jobs_pods_carry_the_label_the_policy_selects() -> None:
    """Falsified if the policy could cut the network of anything else: the other build Jobs clone, lock and pull, and
    the API serves, so none of them (nor any rendered workload) may carry the label."""
    inspection = Inspection(python=("python",), roots=(), environment="e", label="l")
    others: list[Any] = [
        build_job("build-x", SITE, "Bootstrap: docker\nFrom: busybox\n", Path("/c")),
        lock_job("lock-x", SITE, "ghcr.io/prefix-dev/pixi:0.1", "[project]\n"),
        uv_lock_job("uvlock-x", SITE, "ghcr.io/prefix-dev/pixi:0.1", "[project]\n"),
        inspection_job("inspect-x", SITE, "ghcr.io/x/y@sha256:" + "0" * 64, inspection),
    ]
    for job in others:
        assert ARTIFACT_NETWORK_LABEL not in (job.spec.template.metadata.labels or {}), job.metadata.name
    for document in _render(RKE):
        if document.get("kind") == "NetworkPolicy":
            continue
        labels = document.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
        assert ARTIFACT_NETWORK_LABEL not in labels, document["metadata"]["name"]
