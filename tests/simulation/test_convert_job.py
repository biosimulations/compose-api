"""The artifact Job (build_k8s.artifact_job): three steps, and only the last touches the shared store. The fetch step
alone holds the token; scratch is size-limited; every step is unprivileged and as the service user; a site without a
service uid is refused (fail closed)."""

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from compose_api.simulation.build_k8s import SCRATCH_CAP_FACTOR, SCRATCH_DIR, BuildSite, K8sBuilds, artifact_job

SITE = BuildSite(
    namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/projects/CRBM",
    pvc_sub_path="", run_as_uid=16997, run_as_gid=10000, supplemental_groups=(), timeout_seconds=600,
)  # fmt: skip
CAP = 2 * 1024**3


def _job(site: BuildSite = SITE) -> Any:
    return artifact_job(
        "artifact-abc-x", site, repository="vivarium-collective/compose-builder-private", run_id=987, artifact_id=55,
        sha256="a" * 64, image_bytes=1000, max_bytes=CAP, final=Path("/projects/CRBM/images/abc.sif"),
        fetch_image="ghcr.io/biosimulations/compose-api:0.7.129", accounts_configmap="accounts-16997",
    )  # fmt: skip


def _steps(job: Any) -> dict[str, Any]:
    spec = job.spec.template.spec
    return {c.name: c for c in [*spec.init_containers, *spec.containers]}


def test_three_steps_fetch_convert_then_copy_in_that_order() -> None:
    spec = _job().spec.template.spec
    assert [c.name for c in spec.init_containers] == ["fetch", "convert"]
    assert [c.name for c in spec.containers] == ["copy"]


def test_only_the_copy_step_mounts_the_shared_store() -> None:
    steps = _steps(_job())
    mounted = {name: {m.name for m in c.volume_mounts} for name, c in steps.items()}
    assert "shared" in mounted["copy"]
    assert all("shared" not in mounted[name] for name in ("fetch", "convert"))


def test_only_the_fetch_step_holds_the_token() -> None:
    steps = _steps(_job())
    holds = {name: any(m.name == "artifact-credentials" for m in c.volume_mounts) for name, c in steps.items()}
    assert holds == {"fetch": True, "convert": False, "copy": False}
    secret = next(v for v in _job().spec.template.spec.volumes if v.name == "artifact-credentials")
    assert secret.secret.secret_name.startswith("artifact-abc-x")
    assert secret.secret.items[0].mode == 0o440


def test_the_fetch_step_runs_the_download_entry_point_in_the_compose_image() -> None:
    fetch = _steps(_job())["fetch"]
    assert fetch.image == "ghcr.io/biosimulations/compose-api:0.7.129"
    assert fetch.command == ["python", "-m", "compose_api.environments.builder_artifacts"]
    env = {e.name: e.value for e in fetch.env}
    assert env["ARTIFACT_ID"] == "55" and env["MAX_BYTES"] == str(CAP) and env["IMAGE_BYTES"] == "1000"


def test_the_convert_step_builds_from_the_archive_in_scratch_with_no_fakeroot() -> None:
    command = " ".join(_steps(_job())["convert"].command)
    assert "apptainer build /scratch/image.sif docker-archive:/scratch/image.tar" in command
    assert "--fakeroot" not in command


def test_the_copy_step_writes_the_final_path_through_a_partial_file_and_a_rename() -> None:
    command = " ".join(_steps(_job())["copy"].command)
    assert "/projects/CRBM/images/abc.sif.part" in command
    assert command.index(".part") < command.index("mv ")


def test_scratch_is_a_hard_limit_of_the_cap_times_the_factor() -> None:
    scratch = next(v for v in _job().spec.template.spec.volumes if v.name == "scratch")
    assert scratch.empty_dir.size_limit == str(SCRATCH_CAP_FACTOR * CAP)


def test_every_step_is_unprivileged_as_the_service_user_with_no_capabilities() -> None:
    for name, c in _steps(_job()).items():
        security = c.security_context
        assert security.privileged is False, name
        assert security.allow_privilege_escalation is False, name
        assert security.run_as_user == 16997 and security.run_as_group == 10000, name
        assert security.capabilities.drop == ["ALL"], name


def test_no_service_account_token_and_no_restart() -> None:
    spec = _job().spec.template.spec
    assert spec.automount_service_account_token is False
    assert spec.restart_policy == "Never"
    assert _job().spec.backoff_limit == 0


@pytest.mark.parametrize("uid, gid", [(0, 10000), (16997, 0), (-1, 10000)])
def test_a_site_without_a_service_uid_and_gid_is_refused(uid: int, gid: int) -> None:
    site = BuildSite(
        namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/p",
        pvc_sub_path="", run_as_uid=uid, run_as_gid=gid, supplemental_groups=(), timeout_seconds=600,
    )  # fmt: skip
    with pytest.raises(ValueError, match="non-root"):
        _job(site)


def test_the_token_is_group_readable_by_the_service_gid_not_0400() -> None:
    """A Secret's files are root-owned: 0400 would leave the token unreadable to the service uid. The pod's fs_group
    (the service gid) gives the group read, the way the API pod's own builder key is mounted."""
    job = _job()
    assert job.spec.template.spec.security_context.fs_group == SITE.run_as_gid
    secret = next(v for v in job.spec.template.spec.volumes if v.name == "artifact-credentials")
    assert secret.secret.default_mode == 0o440
    assert secret.secret.items[0].mode == 0o440


def test_apptainer_unpacks_into_scratch_not_the_node_temp_directory() -> None:
    """Falsified if apptainer could unpack the untrusted root filesystem onto the node's /tmp, outside the scratch
    volume's limit (a 2 GiB archive of layers can fill a node)."""
    env = {e.name: e.value for e in _steps(_job())["convert"].env}
    assert env["APPTAINER_TMPDIR"].startswith(SCRATCH_DIR + "/")
    assert env["APPTAINER_CACHEDIR"].startswith(SCRATCH_DIR + "/")
    assert "mkdir -p" in " ".join(_steps(_job())["convert"].command)


def test_each_step_has_an_ephemeral_storage_request_and_limit_when_the_site_sets_one() -> None:
    """Falsified if a step could use node disk without a request (no place for the pod) or a limit (no bound)."""
    job = _job(replace(SITE, ephemeral_storage="8Gi"))
    for name, container in _steps(job).items():
        assert container.resources.requests == {"ephemeral-storage": "8Gi"}, name
        assert container.resources.limits == {"ephemeral-storage": "8Gi"}, name


def test_the_pod_keeps_the_sites_supplemental_groups() -> None:
    """Falsified if the artifact Job dropped the groups the site gives the service user (the build Jobs keep them)."""
    job = _job(replace(SITE, supplemental_groups=(20, 21)))
    assert job.spec.template.spec.security_context.supplemental_groups == [20, 21]


def test_the_copy_refuses_a_symlink_and_writes_a_partial_file_per_pod() -> None:
    """Falsified if a symlink were copied (its target's bytes would land in the store), or two conversions' partial
    files shared one name (a restarted Job could corrupt the SIF another is writing)."""
    script = _steps(_job())["copy"].command[2]
    assert f"[ -L {SCRATCH_DIR}/image.sif ]" in script
    assert "[ ! -f" in script
    assert '"$HOSTNAME"' in script
    assert "exit 1" in script


def test_the_partial_file_name_is_unique_to_the_pod_in_the_copy_command() -> None:
    script = _steps(_job())["copy"].command[2]
    assert "/projects/CRBM/images/abc.sif.part-" in script


def test_the_logs_read_every_step_of_an_artifact_job_in_the_order_they_run() -> None:
    """Falsified if the log route read only a build's clone, build and copy: an artifact Job's fetch line, its reason
    for a failure, would be lost."""
    from types import SimpleNamespace as NS

    read: list[str] = []

    class Core:
        def list_namespaced_pod(self, **_kwargs: Any) -> Any:
            pod = NS(
                metadata=NS(name="p1"),
                spec=NS(init_containers=[NS(name="fetch"), NS(name="convert")], containers=[NS(name="copy")]),
            )
            return NS(items=[pod])

        def read_namespaced_pod_log(self, *, name: str, namespace: str, container: str, tail_lines: int) -> str:
            read.append(container)
            return f"log of {container}"

    builds = K8sBuilds.__new__(K8sBuilds)
    builds.core = cast(Any, Core())
    builds.namespace = "ns"
    text = builds.logs("job")
    assert read == ["fetch", "convert", "copy"]
    assert "== p1 / fetch ==\nlog of fetch" in text


def test_a_container_that_never_started_has_no_log_read() -> None:
    """Falsified if a step after a failed one were read: it has no log, and reading it raises (a traceback each
    time)."""
    from types import SimpleNamespace as NS

    read: list[str] = []

    class Core:
        def list_namespaced_pod(self, **_kwargs: Any) -> Any:
            statuses = [
                NS(name="fetch", state=NS(running=None, terminated=NS(exit_code=1))),
                NS(name="convert", state=NS(running=None, terminated=None, waiting=NS(reason="PodInitializing"))),
            ]
            pod = NS(metadata=NS(name="p1"), status=NS(init_container_statuses=statuses, container_statuses=[]))
            return NS(items=[pod])

        def read_namespaced_pod_log(self, *, name: str, namespace: str, container: str) -> str:
            read.append(container)
            return f"log of {container}"

    builds = K8sBuilds.__new__(K8sBuilds)
    builds.core = cast(Any, Core())
    builds.namespace = "ns"
    assert builds.container_log("job", "convert") == ""
    assert builds.container_log("job", "fetch") == "log of fetch"
    assert read == ["fetch"]


def _dry_run_job(site: BuildSite = SITE) -> Any:
    return artifact_job(
        "artifact-abc-dry", site, repository="vivarium-collective/compose-builder-private", run_id=987, artifact_id=55,
        sha256="a" * 64, image_bytes=1000, max_bytes=CAP, final=None,
        fetch_image="ghcr.io/biosimulations/compose-api:0.7.129", accounts_configmap="accounts-16997",
    )  # fmt: skip


def test_a_dry_run_job_has_no_copy_step_and_no_shared_store() -> None:
    job = _dry_run_job()
    spec = job.spec.template.spec
    assert [c.name for c in spec.init_containers] == ["fetch", "convert"]
    assert [c.name for c in spec.containers] == ["inspect"]
    assert all(v.name != "shared" for v in spec.volumes)
    assert all("shared" not in {m.name for m in c.volume_mounts} for c in [*spec.init_containers, *spec.containers])


def test_a_dry_run_job_inspects_the_converted_sif_and_writes_nothing_shared() -> None:
    inspect = _steps(_dry_run_job())["inspect"]
    assert inspect.command[-1].startswith("set -eu")
    assert f"apptainer inspect {SCRATCH_DIR}/image.sif" in inspect.command[-1]
    assert "cp " not in inspect.command[-1] and "/projects" not in inspect.command[-1]
