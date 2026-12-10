"""Checks on what the Kubernetes overlays deploy for builder versions (docs/plan-builder-versions.md): the builder App's
key reaches the API where the service reads it, and the production config turns builder versions on for public entries
alone: private entries stay refused until a private build's image can come back to the cluster."""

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
PRODUCTION_BUILDER = {
    "ENVIRONMENT_BUILDER_ROLE": "builder",
    "BUILDER_REPOSITORY": "vivarium-collective/compose-builder",
    "BUILDER_REPOSITORY_ID": "1490540320",
    "BUILDER_REPOSITORY_OWNER_ID": "69697532",
    "BUILDER_WORKFLOW_SHAS": "18c05f008d4a1dd70e1221bb3804f6ba81224efc",
    "BUILDER_AUDIENCE": "https://compose.cam.uchc.edu",
    "BUILDER_APP_ID": "6152041",
}
RKE_OVERLAY = KUSTOMIZE / "overlays" / "compose-api-rke"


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


def test_the_production_config_names_the_public_builder_repository_and_no_private_one() -> None:
    """Private entries' builds stay off (no BUILDER_ROLE_REPOSITORIES) until their image can come back to the cluster;
    BUILDER_WORKFLOW and BUILDER_APP_KEY_FILE keep their defaults."""
    values = _read_env(PRODUCTION_ENV)
    assert {key: values.get(key) for key in BUILDER_KEYS} == PRODUCTION_BUILDER
    for key in ("BUILDER_ROLE_REPOSITORIES", "BUILDER_WORKFLOW", "BUILDER_APP_KEY_FILE"):
        assert key not in values


def _deployed_settings(overlay: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The settings the service starts with from the API's environment as the overlay deploys it (its api-config
    ConfigMap): settings it refuses would raise here, as they would stop it starting."""
    for key, value in _rendered_api_config(_render_overlay(overlay)).items():
        monkeypatch.setenv(key, value)
    return Settings()


def test_the_production_overlay_starts_the_service_with_public_builder_versions_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _deployed_settings(RKE_OVERLAY, monkeypatch)
    assert BuilderRepository.of(settings) == BuilderRepository(
        name="vivarium-collective/compose-builder",
        repository_id="1490540320",
        owner_id="69697532",
        workflow=".github/workflows/build.yml",
        approved_workflow_shas=frozenset({"18c05f008d4a1dd70e1221bb3804f6ba81224efc"}),
        audience="https://compose.cam.uchc.edu",
    )
    assert settings.environment_builder_role == "builder"
    assert settings.builder_app_id == "6152041"
    assert settings.builder_app_id != settings.github_app_id
    assert settings.builder_role_repositories == []


def test_the_production_overlay_deploys_the_builder_apps_sealed_key() -> None:
    """The key the service mounts is in the overlay, sealed for the API's namespace, under the item the volume reads."""
    documents: list[Any] = _render_overlay(RKE_OVERLAY)
    [sealed] = [d for d in documents if d.get("kind") == "SealedSecret" and d["metadata"]["name"] == "builder-app"]
    assert sealed["metadata"]["namespace"] == "compose-api-rke"
    assert set(sealed["spec"]["encryptedData"]) == {"private-key.pem"}
    assert "PRIVATE KEY" not in (RKE_OVERLAY / "secret-builder-app.yaml").read_text()


def test_the_local_overlay_starts_the_service_with_builder_versions_off(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _deployed_settings(LOCAL_OVERLAY, monkeypatch)
    assert BuilderRepository.of(settings) is None
    assert settings.environment_builder_role == ""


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
