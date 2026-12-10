"""The production deployment of artifact builds (docs/plan-builder-versions.md, step 6): the service user's passwd
ConfigMap, the two settings that name it and the fetch step's image, rendered into the rke overlay and nowhere else.

The uid and gid are read from the production config, never written here, so a change to the service user moves the
ConfigMap with it or fails this test. The fetch image is the overlay's own newTag for compose-api, so a release bump
that changes one and not the other fails this test.
"""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from compose_api.config import REPO_ROOT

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


def test_the_rke_overlay_names_the_accounts_configmap_and_the_release_fetch_image() -> None:
    documents = _render(RKE)
    config = _api_config(documents)
    assert config["BUILD_K8S_ACCOUNTS_CONFIGMAP"] == ACCOUNTS
    assert len(_named(documents, "ConfigMap", ACCOUNTS)) == 1
    assert config["BUILD_K8S_FETCH_IMAGE"] == f"{IMAGE}:{_image_tag(RKE)}", (
        "the fetch step runs the release the API runs: its tag is the overlay's own newTag for compose-api"
    )


def test_the_local_overlay_renders_neither_the_configmap_nor_the_artifact_settings() -> None:
    documents = _render(LOCAL)
    assert _named(documents, "ConfigMap", ACCOUNTS) == []
    config = _api_config(documents)
    assert config.get("BUILD_K8S_FETCH_IMAGE", "") == ""
    assert config.get("BUILD_K8S_ACCOUNTS_CONFIGMAP", "") == ""
