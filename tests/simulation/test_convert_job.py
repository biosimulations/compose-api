"""The artifact Job (build_k8s.artifact_job): five steps, no token anywhere in it, a pod with no network, and only the
steps that move a file (the staged zip in, the SIF out) mount the shared store. Scratch is size-limited;
every step is unprivileged and as the service user, with no capability, the runtime's default seccomp profile and a
read-only root filesystem; a site without a service uid is refused (fail closed)."""

import ast
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from compose_api.config import SCRATCH_CAP_FACTOR, get_settings, override_settings
from compose_api.environments import artifact_extract
from compose_api.simulation import build_k8s
from compose_api.simulation.build_k8s import (
    ARTIFACT_NETWORK_LABEL,
    ARTIFACT_NETWORK_NONE,
    ARTIFACT_PYTHON,
    SCRATCH_DIR,
    BuildSite,
    K8sBuilds,
    artifact_job,
    conversion_name,
    submit_artifact,
)
from compose_api.simulation.hpc_utils import get_builder_artifact_staging_dir, get_slurm_singularity_container_file

SITE = BuildSite(
    namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/projects/CRBM",
    pvc_sub_path="", run_as_uid=16997, run_as_gid=10000, supplemental_groups=(), timeout_seconds=600,
)  # fmt: skip
CAP = 2 * 1024**3
STAGING = Path("/projects/CRBM/compose_api/prod/builder-artifacts/artifact-abc-x")
ARTIFACT_IMAGE = "ghcr.io/biosimulations/compose-api:0.7.134"


def _job(site: BuildSite = SITE, staging: Path = STAGING) -> Any:
    return artifact_job(
        "artifact-abc-x", site, staging=staging, sha256="a" * 64, image_bytes=1000, max_bytes=CAP,
        final=Path("/projects/CRBM/images/abc.sif"), artifact_image=ARTIFACT_IMAGE,
        accounts_configmap="accounts-16997",
    )  # fmt: skip


def _steps(job: Any) -> dict[str, Any]:
    spec = job.spec.template.spec
    return {c.name: c for c in [*spec.init_containers, *spec.containers]}


def _mounts(container: Any) -> dict[str, Any]:
    return {m.mount_path: m for m in (container.volume_mounts or [])}


def test_five_steps_fence_stage_extract_convert_then_copy_in_that_order() -> None:
    spec = _job().spec.template.spec
    assert [c.name for c in spec.init_containers] == ["fence", "stage", "extract", "convert"]
    assert [c.name for c in spec.containers] == ["copy"]


def test_no_step_holds_a_token_and_the_pod_carries_no_secret() -> None:
    """Falsified if any credential reached this Job: the API downloads the artifact and revokes its token before the Job
    exists, so nothing in the pod (no Secret volume, no token variable, no service account token) can be a token, even
    after a compromised conversion."""
    job = _job()
    spec = job.spec.template.spec
    assert all(v.secret is None for v in spec.volumes)
    assert spec.automount_service_account_token is False
    for name, container in _steps(job).items():
        assert not any("TOKEN" in e.name.upper() or "SECRET" in e.name.upper() for e in container.env or []), name
        assert not any(
            "token" in m.mount_path or "credential" in m.mount_path for m in container.volume_mounts or []
        ), name


def test_the_pod_carries_the_label_the_network_policy_selects() -> None:
    """Falsified if the pod could lose the label the production NetworkPolicy selects (and so have a network)."""
    template = _job().spec.template
    assert template.metadata.labels[ARTIFACT_NETWORK_LABEL] == ARTIFACT_NETWORK_NONE
    assert template.metadata.labels["compose-api-build"] == "artifact-abc-x"  # still found by the log and state routes


def test_only_the_stage_and_copy_steps_mount_the_shared_store_and_only_the_copy_writes_it() -> None:
    """Falsified if a step that opens the untrusted archive could see the store, or a step other than the last could
    write it."""
    steps = _steps(_job())
    mounted = {name: SITE.pvc_mount_path in _mounts(c) for name, c in steps.items()}
    assert mounted == {"fence": False, "stage": True, "extract": False, "convert": False, "copy": True}
    assert _mounts(steps["stage"])[SITE.pvc_mount_path].read_only is True
    assert _mounts(steps["copy"])[SITE.pvc_mount_path].read_only is not True  # it writes the SIF
    assert set(_mounts(steps["extract"])) == {SCRATCH_DIR}


@pytest.mark.parametrize("sub_path", ["", "home/svc"])
def test_no_step_mounts_a_folder_of_the_store_by_sub_path(sub_path: str) -> None:
    """Falsified if a step mounted the staging folder by ``subPath``: the kubelet resolves it as root, which the shared
    filesystem squashes, and the folder is owner-only, so the pod would sit in CreateContainerConfigError until the
    Job's deadline. Every mount of the store is the site's own."""
    for name, container in _steps(_job(replace(SITE, pvc_sub_path=sub_path))).items():
        for mount in container.volume_mounts or []:
            if mount.name == "shared":
                assert (mount.mount_path, mount.sub_path) == (SITE.pvc_mount_path, sub_path or None), name


def _run_stage(tmp_path: Path, staging: Path) -> "subprocess.CompletedProcess[str]":
    """The stage step's own script, run by bash, with this test's folders as the store and scratch."""
    site = replace(SITE, pvc_mount_path=str(tmp_path / "store"))
    script = _steps(_job(site, staging))["stage"].command[2].replace(f"{SCRATCH_DIR}/", f"{tmp_path}/scratch/")
    (tmp_path / "scratch").mkdir(exist_ok=True)
    return subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, check=False)  # noqa: S603 - the Job's own script


def test_the_stage_step_copies_the_staged_zip_to_scratch_byte_for_byte(tmp_path: Path) -> None:
    staging = tmp_path / "store" / "builder artifacts" / "x"  # a space: the path is quoted
    staging.mkdir(parents=True)
    (staging / "image.zip").write_bytes(b"PK\x03\x04 not opened")
    done = _run_stage(tmp_path, staging)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "scratch" / "image.zip").read_bytes() == b"PK\x03\x04 not opened"


@pytest.mark.parametrize("kind", ["missing", "a symlink", "a folder"])
def test_the_stage_step_refuses_anything_but_a_regular_file_with_a_line_the_service_reads(
    tmp_path: Path, kind: str
) -> None:
    """Falsified if a symlink were followed (another file of the store would enter the build), or if the refusal were
    not one the service reads back as the version's reason."""
    staging = tmp_path / "store" / "x"
    staging.mkdir(parents=True)
    if kind == "a symlink":
        (tmp_path / "store" / "other").write_bytes(b"another file")
        (staging / "image.zip").symlink_to(tmp_path / "store" / "other")
    if kind == "a folder":
        (staging / "image.zip").mkdir()
    done = _run_stage(tmp_path, staging)
    assert done.returncode == 1
    assert done.stderr.startswith(artifact_extract.LINE_PREFIX)
    assert not (tmp_path / "scratch" / "image.zip").exists()


@pytest.mark.parametrize(
    "staging",
    [
        Path("/elsewhere/builder-artifacts/x"),
        Path("/projects/CRBM"),
        Path("/projects/CRBM/../etc/x"),
        Path("/projects/CRBMX/x"),
    ],
)
def test_a_staging_folder_that_is_not_a_folder_on_the_store_is_refused(staging: Path) -> None:
    """Falsified if the Job could be made to mount a path outside the store, the whole store as the staging folder, or a
    sibling of the mount that merely shares its prefix."""
    with pytest.raises(ValueError, match="not a folder on the shared store"):
        _job(staging=staging)


def test_the_fence_runs_first_and_mounts_nothing() -> None:
    """Falsified if the step that proves the pod is offline could touch the archive, scratch or the store."""
    fence = _steps(_job())["fence"]
    assert _job().spec.template.spec.init_containers[0].name == "fence"
    assert not fence.volume_mounts and not fence.env


def test_the_job_steps_run_the_images_own_interpreter_and_module() -> None:
    """Falsified if the steps ran the system `python` of the compose-api image: it has none of the image's packages (the
    production image's `python` cannot import httpx; its venv's can), so a step run through it can never be known to
    work."""
    for name, step in (("fence", "fence"), ("extract", "extract")):
        container = _steps(_job())[name]
        assert container.image == ARTIFACT_IMAGE
        assert container.command == [ARTIFACT_PYTHON, "-m", "compose_api.environments.artifact_extract", step]
    assert ARTIFACT_PYTHON == "/app/.venv/bin/python"


def test_the_module_the_job_runs_imports_nothing_but_the_standard_library() -> None:
    """Falsified if the Job's module gained an import of the service or of a package: the steps run before any trust
    exists in the pod, offline, and must not depend on settings, a database or a GitHub client being importable."""
    tree = ast.parse(Path(artifact_extract.__file__).read_text())
    imported = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported - set(sys.stdlib_module_names)


def test_the_extract_step_is_given_the_reports_size_and_sha256_and_the_cap() -> None:
    env = {e.name: e.value for e in _steps(_job())["extract"].env}
    assert env == {
        "ZIP": f"{SCRATCH_DIR}/image.zip",
        "DEST": f"{SCRATCH_DIR}/image.tar",
        "SHA256": "a" * 64,
        "IMAGE_BYTES": "1000",
        "MAX_BYTES": str(CAP),
    }


def test_the_convert_step_builds_from_the_archive_in_scratch_with_no_fakeroot() -> None:
    command = " ".join(_steps(_job())["convert"].command)
    assert "apptainer build /scratch/image.sif docker-archive:/scratch/image.tar" in command
    assert "--fakeroot" not in command
    # the zip is gone before the build takes its room: scratch holds no more during it than the archive and its tree
    assert command.index("rm -f /scratch/image.zip") < command.index("apptainer build")
    assert _steps(_job())["convert"].image == SITE.image


def test_the_copy_step_writes_the_final_path_through_a_partial_file_and_a_rename() -> None:
    command = " ".join(_steps(_job())["copy"].command)
    assert "/projects/CRBM/images/abc.sif.part" in command
    assert command.index(".part") < command.index("mv ")


def test_scratch_is_a_hard_limit_of_the_cap_times_the_factor() -> None:
    scratch = next(v for v in _job().spec.template.spec.volumes if v.name == "scratch")
    assert scratch.empty_dir.size_limit == str(SCRATCH_CAP_FACTOR * CAP)


def test_every_step_is_unprivileged_as_the_service_user_with_no_capabilities_and_a_read_only_root() -> None:
    for name, c in _steps(_job()).items():
        security = c.security_context
        assert security.privileged is False, name
        assert security.allow_privilege_escalation is False, name
        assert security.run_as_non_root is True, name
        assert security.run_as_user == 16997 and security.run_as_group == 10000, name
        assert security.capabilities.drop == ["ALL"], name
        assert security.read_only_root_filesystem is True, name


def test_the_pod_uses_the_runtimes_default_seccomp_profile() -> None:
    """Falsified if the untrusted conversion ran with an unconfined syscall filter."""
    assert _job().spec.template.spec.security_context.seccomp_profile.type == "RuntimeDefault"


def test_no_service_account_token_no_service_links_and_no_restart() -> None:
    """Falsified if the pod could be told where the other services of the namespace are, or restart a failed step."""
    spec = _job().spec.template.spec
    assert spec.automount_service_account_token is False
    assert spec.enable_service_links is False
    assert spec.restart_policy == "Never"
    assert _job().spec.backoff_limit == 0
    assert _job().spec.active_deadline_seconds == SITE.timeout_seconds


@pytest.mark.parametrize("uid, gid", [(0, 10000), (16997, 0), (-1, 10000)])
def test_a_site_without_a_service_uid_and_gid_is_refused(uid: int, gid: int) -> None:
    site = replace(SITE, run_as_uid=uid, run_as_gid=gid)
    with pytest.raises(ValueError, match="non-root"):
        _job(site)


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
        assert container.resources.requests["ephemeral-storage"] == "8Gi", name
        assert container.resources.limits["ephemeral-storage"] == "8Gi", name
    for name, container in _steps(_job()).items():  # a site that sets none: none is asked for
        assert "ephemeral-storage" not in container.resources.requests, name
        assert "ephemeral-storage" not in container.resources.limits, name


def _bytes(quantity: str) -> float:
    from kubernetes.utils.quantity import parse_quantity

    return float(parse_quantity(quantity))  # type: ignore[no-untyped-call]


def test_every_step_has_a_memory_limit_and_asks_for_its_cpu_and_none_is_limited_on_cpu() -> None:
    """Falsified if a step could take any amount of its node's memory (the extract reads the whole central directory of
    an untrusted zip, the convert builds the image of an untrusted tree), if a step asked for more memory than it may
    use (the cluster refuses such a pod), or if a CPU limit throttled the conversion (a step asks for its CPU and is
    never limited on it)."""
    for name, container in _steps(_job()).items():
        requests, limits = container.resources.requests, container.resources.limits
        assert "memory" in limits and "cpu" in requests and "cpu" not in limits, name
        assert _bytes(requests["memory"]) <= _bytes(limits["memory"]), name


def _job_with_cap(cap: int) -> Any:
    return artifact_job(
        "artifact-abc-x", SITE, staging=STAGING, sha256="a" * 64, image_bytes=1000, max_bytes=cap,
        final=Path("/projects/CRBM/images/abc.sif"), artifact_image=ARTIFACT_IMAGE,
        accounts_configmap="accounts-16997",
    )  # fmt: skip


def _converts_memory_limit(cap: int) -> float:
    return _bytes(_steps(_job_with_cap(cap))["convert"].resources.limits["memory"])


@pytest.mark.parametrize("cap", [1, 100 * 1024**2, 341 * 1024**2, 342 * 1024**2, 343 * 1024**2, 2 * 1024**3])
def test_no_step_asks_for_more_memory_than_its_limit_whatever_the_cap(cap: int) -> None:
    """Falsified if a cap small enough that its multiple falls below the convert's memory request (1 GiB: a cap under
    342 MiB) made a Job the cluster refuses, which would fail every private build with a reason about the Job, not the
    setting."""
    for name, container in _steps(_job_with_cap(cap)).items():
        requests, limits = container.resources.requests, container.resources.limits
        assert _bytes(requests["memory"]) <= _bytes(limits["memory"]), (name, cap)


def test_the_converts_memory_limit_follows_the_cap_and_leaves_room_above_it() -> None:
    """Falsified if the convert, which builds the image of an archive of up to the cap, were limited to no more than
    that size (the tree it unpacks and the caches it builds with need room beyond it: a legitimate image would be
    killed), or by a figure that does not follow the cap (raising the cap would then leave it killed)."""
    assert _converts_memory_limit(CAP) > CAP
    assert _converts_memory_limit(4 * CAP) == 4 * _converts_memory_limit(CAP)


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
    assert "/projects/CRBM/images/abc.sif.part-" in script


def test_the_copys_failure_line_is_one_the_service_reads_back() -> None:
    """Falsified if the copy step's reason were not in the form the service reads from a failed step's log."""
    script = _steps(_job())["copy"].command[2]
    assert f"echo '{artifact_extract.LINE_PREFIX}no regular image.sif was made'" in script


def test_the_logs_read_every_step_of_an_artifact_job_in_the_order_they_run() -> None:
    """Falsified if the log route read only a build's clone, build and copy: an artifact Job's fence and extract lines,
    its reasons for a failure, would be lost."""
    from types import SimpleNamespace as NS

    read: list[str] = []

    class Core:
        def list_namespaced_pod(self, **_kwargs: Any) -> Any:
            pod = NS(
                metadata=NS(name="p1"),
                spec=NS(
                    init_containers=[NS(name="fence"), NS(name="stage"), NS(name="extract"), NS(name="convert")],
                    containers=[NS(name="copy")],
                ),
            )
            return NS(items=[pod])

        def read_namespaced_pod_log(self, *, name: str, namespace: str, container: str, tail_lines: int) -> str:
            read.append(container)
            return f"log of {container}"

    builds = K8sBuilds.__new__(K8sBuilds)
    builds.core = cast(Any, Core())
    builds.namespace = "ns"
    text = builds.logs("job")
    assert read == ["fence", "stage", "extract", "convert", "copy"]
    assert "== p1 / fence ==\nlog of fence" in text


def test_a_container_that_never_started_has_no_log_read() -> None:
    """Falsified if a step after a failed one were read: it has no log, and reading it raises (a traceback each
    time)."""
    from types import SimpleNamespace as NS

    read: list[str] = []

    class Core:
        def list_namespaced_pod(self, **_kwargs: Any) -> Any:
            statuses = [
                NS(name="fence", state=NS(running=None, terminated=NS(exit_code=1))),
                NS(name="extract", state=NS(running=None, terminated=None, waiting=NS(reason="PodInitializing"))),
            ]
            pod = NS(metadata=NS(name="p1"), status=NS(init_container_statuses=statuses, container_statuses=[]))
            return NS(items=[pod])

        def read_namespaced_pod_log(self, *, name: str, namespace: str, container: str) -> str:
            read.append(container)
            return f"log of {container}"

    builds = K8sBuilds.__new__(K8sBuilds)
    builds.core = cast(Any, Core())
    builds.namespace = "ns"
    assert builds.container_log("job", "extract") == ""
    assert builds.container_log("job", "fence") == "log of fence"
    assert read == ["fence"]


@pytest.mark.asyncio
async def test_submit_artifact_makes_one_job_and_no_secret_and_records_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the conversion's wiring drifted from the Job it builds: the Job is named for the version and carries
    its staging folder, report and final path; no Secret is made (the cluster double has no way to make one, and a call
    to it fails here); and the run the monitor polls is recorded under the Job's name."""
    from types import SimpleNamespace

    created: list[Any] = []
    recorded: list[dict[str, Any]] = []

    class Cluster:
        def create(self, job: Any) -> None:
            created.append(job)

    class Hpc:
        async def insert_hpcrun(self, **fields: Any) -> Any:
            recorded.append(fields)
            return SimpleNamespace(database_id=7, **fields)

    monkeypatch.setattr(build_k8s, "k8s_builds", lambda: Cluster())
    version = cast(Any, SimpleNamespace(container_def_hash="d" * 64, database_id=9))
    record = {"image_sha256": "e" * 64, "image_bytes": 4096}
    with override_settings(
        simulation_store_base_path="/projects/CRBM/compose_api",
        build_k8s_namespace="ns",
        build_k8s_pvc_claim="home",
        build_k8s_pvc_mount_path="/projects/CRBM",
        build_k8s_run_as_uid=16997,
        build_k8s_run_as_gid=10000,
        build_k8s_artifact_image=ARTIFACT_IMAGE,
        build_k8s_accounts_configmap="accounts-16997",
    ):
        name = conversion_name(version, "Suffix")
        staging = get_builder_artifact_staging_dir(name)
        run = await submit_artifact(version, record, staging, cast(Any, Hpc()), "Suffix")
        final = get_slurm_singularity_container_file(singularity_hash=version.container_def_hash)
        cap = get_settings().builder_artifact_max_bytes
    assert name == f"convert-{'d' * 12}-suffi"
    [job] = created
    assert job.metadata.name == name
    steps = _steps(job)
    assert {e.name: e.value for e in steps["extract"].env}["SHA256"] == "e" * 64
    assert {e.name: e.value for e in steps["extract"].env}["MAX_BYTES"] == str(cap)
    assert f"cp {staging / 'image.zip'} {SCRATCH_DIR}/image.zip" in steps["stage"].command[2]
    assert staging.parent.name == "builder-artifacts" and staging.name == name
    assert f"{final}.part-" in steps["copy"].command[2] and str(final) in steps["copy"].command[2]
    assert steps["extract"].image == ARTIFACT_IMAGE
    assert (run.external_id, run.backend) == (name, "k8s")
    assert [r["external_id"] for r in recorded] == [name]
