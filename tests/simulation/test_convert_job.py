"""The archive-to-SIF conversion Job (build_k8s.convert_job): the container is unprivileged and as the service user,
converts a docker-archive with apptainer, and carries the passwd entry Apptainer refuses to run without (the A1
local proof, 2026-12-10: "Couldn't determine user account information" for an unknown uid)."""

from pathlib import Path
from typing import Any

from compose_api.simulation.build_k8s import ACCOUNTS_FILE, BuildSite, convert_job

SITE = BuildSite(
    namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/projects/CRBM",
    pvc_sub_path="", run_as_uid=16997, run_as_gid=10000, supplemental_groups=(), timeout_seconds=600,
)  # fmt: skip


def _job() -> Any:
    return convert_job(
        "convert-abc-x", SITE, Path("/projects/CRBM/a/image.tar"), Path("/projects/CRBM/a/image.sif"), "passwd-16997"
    )


def test_the_conversion_is_a_docker_archive_build_with_no_fakeroot_or_privilege() -> None:
    (container,) = _job().spec.template.spec.containers
    command = " ".join(container.command)
    assert "apptainer build /projects/CRBM/a/image.sif docker-archive:/projects/CRBM/a/image.tar" in command
    assert "--fakeroot" not in command
    assert "--privileged" not in command
    assert container.image == SITE.image


def test_the_conversion_container_is_unprivileged_as_the_service_user_with_no_capabilities() -> None:
    (container,) = _job().spec.template.spec.containers
    security = container.security_context
    assert security.privileged is False
    assert security.allow_privilege_escalation is False
    assert security.run_as_user == 16997
    assert security.run_as_group == 10000
    assert security.run_as_non_root is True
    assert security.capabilities.drop == ["ALL"]


def test_the_conversion_mounts_the_passwd_entry_over_etc_passwd_and_the_shared_store() -> None:
    spec = _job().spec.template.spec
    (container,) = spec.containers
    mounts = {m.mount_path: m for m in container.volume_mounts}
    assert mounts[ACCOUNTS_FILE].sub_path == "passwd"
    assert mounts[ACCOUNTS_FILE].read_only is True
    assert mounts["/projects/CRBM"].name == "shared"
    passwd = next(v for v in spec.volumes if v.name == "passwd")
    assert passwd.config_map.name == "passwd-16997"
    assert passwd.config_map.items[0].key == "passwd"
    shared = next(v for v in spec.volumes if v.name == "shared")
    assert shared.persistent_volume_claim.claim_name == "home"


def test_the_conversion_gets_no_service_account_token_and_no_restart() -> None:
    spec = _job().spec.template.spec
    assert spec.automount_service_account_token is False
    assert spec.restart_policy == "Never"
    assert _job().spec.backoff_limit == 0
