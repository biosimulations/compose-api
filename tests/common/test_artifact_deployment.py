"""The production deployment of artifact builds (docs/plan-builder-versions.md, step 6): the service user's passwd
ConfigMap, the two settings that name it and the fence and extract steps' image, and the NetworkPolicy that keeps the
conversion Jobs' pods offline, rendered into the rke overlay and nowhere else.

The uid and gid are read from the production config, never written here, so a change to the service user moves the
ConfigMap with it or fails this test. The artifact image is the overlay's own newTag for compose-api, so a release bump
that changes one and not the other fails this test. The policy selects the label the Job builder puts on its pods, and
only those pods carry it.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from compose_api.simulation.build_k8s import (
    ARTIFACT_MODULE,
    ARTIFACT_NETWORK_LABEL,
    ARTIFACT_NETWORK_NONE,
    ARTIFACT_PYTHON,
    BuildSite,
    Inspection,
    artifact_job,
    build_job,
    inspection_job,
    lock_job,
    reread_job,
    uv_lock_job,
)
from tests.common.test_deployment_auth0_config import (
    KUSTOMIZE,
    LOCAL_OVERLAY,
    PRODUCTION_ENV,
    _read_env,
    _render_overlay,
    _rendered_api_config,
)

RKE = KUSTOMIZE / "overlays" / "compose-api-rke"
WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "main.yml"
CI_STEP = "The conversion Job's step starts in the image"
ACCOUNTS = "compose-api-accounts"
IMAGE = "ghcr.io/biosimulations/compose-api"


def _named(documents: Sequence[Mapping[str, Any]], kind: str, prefix: str) -> list[Mapping[str, Any]]:
    return [
        d for d in documents if d.get("kind") == kind and str(d.get("metadata", {}).get("name", "")).startswith(prefix)
    ]


def _image_tag(overlay: Path) -> str:
    kustomization = yaml.safe_load((overlay / "kustomization.yaml").read_text())
    [image] = [i for i in kustomization["images"] if i["name"] == IMAGE]
    return str(image["newTag"])


def test_the_rke_overlay_renders_the_passwd_entry_for_the_configured_service_user() -> None:
    env = _read_env(PRODUCTION_ENV)
    [accounts] = _named(_render_overlay(RKE), "ConfigMap", ACCOUNTS)
    assert accounts["metadata"]["name"] == ACCOUNTS
    line = accounts["data"]["passwd"].rstrip("\n")
    fields = line.split(":")
    assert fields[0] == "svc_compose", "the service user's name"
    assert fields[2] == env["BUILD_K8S_RUN_AS_UID"], "the passwd uid is the one the Jobs run as"
    assert fields[3] == env["BUILD_K8S_RUN_AS_GID"], "the passwd gid is the one the Jobs run as"


def test_the_artifact_jobs_read_the_store_as_the_user_the_api_writes_it_as() -> None:
    """Falsified if the stage step could not read what the API staged: the zip is mode 0600 in owner-only folders, so
    the Jobs must run as the API pod's own user. And no production mount of the store may be a ``subPath`` (the kubelet
    resolves one as root, which the shared filesystem squashes)."""
    env = _read_env(PRODUCTION_ENV)
    [api] = [d for d in _named(_render_overlay(RKE), "Deployment", "api") if d["metadata"]["name"] == "api"]
    security = api["spec"]["template"]["spec"]["securityContext"]
    assert str(security["runAsUser"]) == env["BUILD_K8S_RUN_AS_UID"]
    assert str(security["runAsGroup"]) == env["BUILD_K8S_RUN_AS_GID"]
    assert env.get("BUILD_K8S_PVC_SUB_PATH", "") == ""


def test_the_artifact_job_mounts_the_store_as_the_build_jobs_already_in_production_do() -> None:
    """Falsified if the artifact Job's use of the shared store drifted from what runs today: its stage step mounts and
    reads as the re-read Job's fetch step does, its copy step writes as a build Job's copy step does."""

    def store(job: Any, step: str) -> tuple[Any, ...]:
        spec = job.spec.template.spec
        [container] = [c for c in [*spec.init_containers, *spec.containers] if c.name == step]
        [mount] = [m for m in container.volume_mounts if m.name == "shared"]
        security = container.security_context
        return (mount.mount_path, mount.sub_path, bool(mount.read_only), security.run_as_user, security.run_as_group)

    artifact: Any = artifact_job(
        "convert-x", SITE, staging=Path("/projects/CRBM/compose_api/prod/builder-artifacts/convert-x"), sha256="a" * 64,
        image_bytes=1, max_bytes=2, final=Path("/projects/CRBM/images/x.sif"), artifact_image=f"{IMAGE}:1",
        accounts_configmap=ACCOUNTS,
    )  # fmt: skip
    inspection = Inspection(python=("python",), roots=(), environment="e", label="l")
    reread = reread_job("reread-x", SITE, Path("/projects/CRBM/images/x.sif"), inspection)
    build = build_job("build-x", SITE, "Bootstrap: docker\nFrom: busybox\n", Path("/projects/CRBM/images/x.sif"))
    assert store(artifact, "stage") == store(reread, "fetch")
    assert store(artifact, "copy") == store(build, "copy")


def test_the_rke_overlay_names_the_accounts_configmap_and_the_release_artifact_image() -> None:
    documents = _render_overlay(RKE)
    config = _rendered_api_config(documents)
    assert config["BUILD_K8S_ACCOUNTS_CONFIGMAP"] == ACCOUNTS
    assert len(_named(documents, "ConfigMap", ACCOUNTS)) == 1
    assert config["BUILD_K8S_ARTIFACT_IMAGE"] == f"{IMAGE}:{_image_tag(RKE)}", (
        "the fence and extract steps run the release the API runs: its tag is the overlay's own newTag for compose-api"
    )


def test_the_local_overlay_renders_neither_the_configmap_nor_the_artifact_settings() -> None:
    documents = _render_overlay(LOCAL_OVERLAY)
    assert _named(documents, "ConfigMap", ACCOUNTS) == []
    config = _rendered_api_config(documents)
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
    [policy] = _named(_render_overlay(RKE), "NetworkPolicy", POLICY)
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
    rendered: list[Any] = _render_overlay(RKE)
    for document in rendered:
        if document.get("kind") == "NetworkPolicy":
            continue
        labels = document.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
        assert ARTIFACT_NETWORK_LABEL not in labels, document["metadata"]["name"]


def test_the_api_may_read_only_the_accounts_configmap_its_settings_name() -> None:
    """Falsified if the API's service account could read any ConfigMap of its namespace (it reads one: whether the
    passwd ConfigMap the artifact Jobs mount is deployed), or if the one it may read were not the one its settings name
    (every artifact build would then stop at a refusal that is not a missing ConfigMap)."""
    documents = _render_overlay(RKE)
    [role] = _named(documents, "Role", "compose-api-builds")
    [rule] = [r for r in role["rules"] if "configmaps" in r["resources"]]
    assert rule["verbs"] == ["get"]
    assert rule["resourceNames"] == [_rendered_api_config(documents)["BUILD_K8S_ACCOUNTS_CONFIGMAP"]]


def test_the_ci_image_step_starts_the_jobs_step_as_the_job_runs_it() -> None:
    """Falsified if the CI step that starts the conversion Job's step in the freshly built image could pass while the
    Job could not run: another interpreter or module than the Job's command, another user than production's service
    user (a file of the image that user cannot read), a writable root filesystem, a network, or a capability the Job's
    pod has not."""
    env = _read_env(PRODUCTION_ENV)
    [step] = [s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["image"]["steps"] if s.get("name") == CI_STEP]
    command = str(step["run"])
    assert f"{ARTIFACT_PYTHON} -m {ARTIFACT_MODULE} extract" in command
    assert f"--user {env['BUILD_K8S_RUN_AS_UID']}:{env['BUILD_K8S_RUN_AS_GID']}" in command
    for flag in ("--read-only", "--network none", "--cap-drop ALL"):
        assert flag in command, flag
