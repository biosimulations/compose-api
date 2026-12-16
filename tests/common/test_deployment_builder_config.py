"""Checks on what the Kubernetes overlays deploy for builder versions (docs/plan-builder-versions.md): the builder App's
key reaches the API where the service reads it, and the production config turns builder versions on for the public
builder repository and for the private one of v2ecoli's access role, whose builds come back as run artifacts."""

import json
import os
import posixpath
import subprocess
from pathlib import Path
from typing import Any

import pytest

from compose_api.config import BuilderRoleRepository, Settings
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
#: the builder commit the public repository is at (its ruleset refuses a force push) and the one `assets/builder` is now
#: (tests/common/test_create_builder_repository.py holds the second to the files)
PUBLIC_BUILDER_COMMIT = "18c05f008d4a1dd70e1221bb3804f6ba81224efc"
ASSETS_BUILDER_COMMIT = "df5b7aa77dd5ba76540f2876d29f573547230318"
PRODUCTION_BUILDER = {
    "ENVIRONMENT_BUILDER_ROLE": "builder",
    "BUILDER_REPOSITORY": "vivarium-collective/compose-builder",
    "BUILDER_REPOSITORY_ID": "1490540320",
    "BUILDER_REPOSITORY_OWNER_ID": "69697532",
    "BUILDER_WORKFLOW_SHAS": f"{PUBLIC_BUILDER_COMMIT},{ASSETS_BUILDER_COMMIT}",
    "BUILDER_AUDIENCE": "https://compose.cam.uchc.edu",
    "BUILDER_APP_ID": "6152041",
}
#: v2ecoli's real image as the builder workflow saves it (a classic `docker save`: uncompressed layers), measured on
#: 15 Dec 2026 by running the workflow's own lock and build steps on the private source at a student branch's commit
#: (3.61 GiB; 1,321,558,016 bytes in a containerd-store archive, whose layers stay compressed). A cap below it would
#: refuse the first private build after its run had spent the minutes.
V2ECOLI_ARCHIVE_BYTES = 3_881_246_720
V2ECOLI_BUILDER = BuilderRoleRepository(
    role="repo-v2ecoli",
    repository="vivarium-collective/repo-v2ecoli-builder",
    repository_id="1490258893",
    owner_id="69697532",
)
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


def test_the_production_config_names_the_public_builder_repository_and_v2ecolis_private_one() -> None:
    """BUILDER_WORKFLOW and BUILDER_APP_KEY_FILE keep their defaults; the private repository is the access role's
    (`repo-v2ecoli`, the role the manifest's v2ecoli entry names) and no other role has one."""
    values = _read_env(PRODUCTION_ENV)
    assert {key: values.get(key) for key in BUILDER_KEYS} == PRODUCTION_BUILDER
    for key in ("BUILDER_WORKFLOW", "BUILDER_APP_KEY_FILE"):
        assert key not in values
    assert json.loads(values["BUILDER_ROLE_REPOSITORIES"]) == [V2ECOLI_BUILDER.model_dump()]


def _deployed_settings(overlay: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """The settings the service starts with from the API's environment as the overlay deploys it (its api-config
    ConfigMap): settings it refuses would raise here, as they would stop it starting."""
    for key, value in _rendered_api_config(_render_overlay(overlay)).items():
        monkeypatch.setenv(key, value)
    return Settings()


def test_the_production_overlay_starts_the_service_with_public_and_v2ecoli_builder_versions_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settings as the overlay deploys them are accepted whole: a role's repository needs the artifact settings
    (the Kubernetes backend, the artifact image, the service user's passwd ConfigMap), which the overlay brings."""
    settings = _deployed_settings(RKE_OVERLAY, monkeypatch)
    assert BuilderRepository.of(settings) == BuilderRepository(
        name="vivarium-collective/compose-builder",
        repository_id="1490540320",
        owner_id="69697532",
        workflow=".github/workflows/build.yml",
        approved_workflow_shas=frozenset({PUBLIC_BUILDER_COMMIT, ASSETS_BUILDER_COMMIT}),
        audience="https://compose.cam.uchc.edu",
    )
    assert settings.environment_builder_role == "builder"
    assert settings.builder_app_id == "6152041"
    assert settings.builder_app_id != settings.github_app_id
    assert settings.builder_role_repositories == [V2ECOLI_BUILDER]
    assert settings.builder_artifact_max_bytes >= V2ECOLI_ARCHIVE_BYTES, (
        "the default 2 GiB would refuse v2ecoli's image"
    )
    assert settings.build_backend == "k8s"
    assert settings.build_k8s_artifact_image.startswith("ghcr.io/biosimulations/compose-api:")
    assert settings.build_k8s_accounts_configmap == "compose-api-accounts"


def test_the_production_overlay_deploys_the_builder_apps_sealed_key() -> None:
    """The key the service mounts is in the overlay, sealed for the API's namespace, under the item the volume reads."""
    documents: list[Any] = _render_overlay(RKE_OVERLAY)
    [sealed] = [d for d in documents if d.get("kind") == "SealedSecret" and d["metadata"]["name"] == "builder-app"]
    assert sealed["metadata"]["namespace"] == "compose-api-rke"
    assert set(sealed["spec"]["encryptedData"]) == {"private-key.pem"}
    assert "PRIVATE KEY" not in (RKE_OVERLAY / "secret-builder-app.yaml").read_text()


def test_the_local_overlay_starts_the_service_with_builder_versions_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the local cluster, which shares the production config, kept the production role repository: it must
    never take, or start, a run of a private builder repository."""
    settings = _deployed_settings(LOCAL_OVERLAY, monkeypatch)
    assert BuilderRepository.of(settings) is None
    assert settings.environment_builder_role == ""
    assert settings.builder_role_repositories == []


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
