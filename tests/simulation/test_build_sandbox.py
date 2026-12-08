"""The sandbox build Job (compose_api/simulation/build_sandbox.py, docs/plan-builder-versions.md, "Private entries
(step 3)") as a security contract: read from the Job as rendered, each property the containment rests on, so a change
that loosens one fails here. The scripts' own behaviour is tested by running them (the fence, and what assemble takes,
here, with bash; the whole build in Docker, opt-in, below)."""

import base64
import json
import os
import shutil
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from kubernetes import client as k8s

from compose_api.environments import pixi
from compose_api.environments.source_credentials import PrivateSource
from compose_api.simulation import build_sandbox
from compose_api.simulation.build_k8s import BuildSite, Inspection, PrivateBuild
from compose_api.simulation.build_sandbox import (
    ASSEMBLE,
    COPY,
    FENCE,
    INSTALL,
    MAX_FILE_BYTES,
    SandboxSite,
    sandbox_job,
)

PIXI_IMAGE = "ghcr.io/prefix-dev/pixi@sha256:17e1043a38e45b12db5c5339815de0d8973886fd76c922d705d823e146fff4d8"
SITE = BuildSite(
    namespace="compose-api-rke",
    image="ghcr.io/apptainer/apptainer:1.3.6",
    pvc_claim="compose-api-home-pvc",
    pvc_mount_path="/projects/CRBM",
    pvc_sub_path="",
    run_as_uid=16997,
    run_as_gid=10000,
    supplemental_groups=(10000, 10001),
    timeout_seconds=7200,
)
SANDBOX = SandboxSite(
    namespace="compose-api-sandbox",
    run_as_uid=65532,
    run_as_gid=65532,
    fence_targets=("compose-api.compose-api-rke.svc:8000", "cfs15.example.edu:2049"),
    passwd_configmap="sandbox-passwd",  # noqa: S106
    images_claim="compose-api-sandbox-images",
    cpu="4",
    memory="16Gi",
    ephemeral_storage="60Gi",
)
CONTAINER = Path("/projects/CRBM/compose_api/prod/images/abc123.sif")
PRIVATE = PrivateBuild(
    (PrivateSource(url="https://github.com/vivarium-collective/v2ecoli", commit="a" * 40),), PIXI_IMAGE, lock=""
)
TOML = (
    '[workspace]\nname = "w"\n\n[pypi-dependencies]\nw = { url = "https://example.org/w.whl#sha256='
    + "b" * 64
    + '" }\n'
)


def _job(private: PrivateBuild | None = PRIVATE) -> k8s.V1Job:
    variables, entrypoint = pixi.image_config(["v2ecoli.types:tables"])
    inspection = Inspection(python=pixi.PYTHON, roots=("v2ecoli",), environment="mash", label="mash@1")
    return sandbox_job(
        "sandbox-abc123-x1",
        SITE,
        SANDBOX,
        pixi_image=PIXI_IMAGE,
        toml=TOML,
        runner="print('runner')\n",
        variables=variables,
        entrypoint=entrypoint,
        container=CONTAINER,
        inspection=inspection,
        private=private,
    )


def _pod(job: k8s.V1Job) -> k8s.V1PodSpec:
    assert job.spec is not None and job.spec.template.spec is not None
    return job.spec.template.spec


def _containers(job: k8s.V1Job) -> dict[str, k8s.V1Container]:
    pod = _pod(job)
    return {c.name: c for c in [*(pod.init_containers or []), *pod.containers]}


def _mounts(container: k8s.V1Container) -> dict[str, list[k8s.V1VolumeMount]]:
    found: dict[str, list[k8s.V1VolumeMount]] = {}
    for mount in container.volume_mounts or []:
        found.setdefault(mount.name, []).append(mount)
    return found


@pytest.mark.parametrize("private", [PRIVATE, None], ids=["private sources", "none"])
def test_every_container_runs_unprivileged_as_the_sandboxs_own_user_with_nothing_to_escalate(
    private: PrivateBuild | None,
) -> None:
    """PodSecurity `restricted`, and more: no container may be privileged or escalate, every capability is dropped,
    the root filesystem is read-only, the pod runs as the sandbox's own user (never root, never the service user, with
    none of its groups) under the runtime's seccomp profile, on no host namespace. Only the copy, which runs nothing of
    the build's, runs as the service user, who owns the images folder it writes."""
    job = _job(private)
    pod = _pod(job)
    assert pod.security_context is not None
    sandbox = (pod.security_context.run_as_user, pod.security_context.run_as_group)
    assert sandbox == (SANDBOX.run_as_uid, SANDBOX.run_as_gid) and not {16997, 10000} & set(sandbox)
    assert pod.security_context.fs_group == SANDBOX.run_as_gid and not pod.security_context.supplemental_groups
    assert pod.security_context.run_as_non_root is True
    assert pod.security_context.seccomp_profile is not None
    assert pod.security_context.seccomp_profile.type == "RuntimeDefault"
    assert not pod.host_network and not pod.host_pid and not pod.host_ipc
    for name, container in _containers(job).items():
        context = container.security_context
        assert context is not None, name
        assert context.privileged is False, name
        assert context.allow_privilege_escalation is False, name
        assert context.read_only_root_filesystem is True, name
        assert context.capabilities is not None and context.capabilities.drop == ["ALL"], name
        assert not context.capabilities.add, name
        as_user = (context.run_as_user, context.run_as_group)
        assert as_user == ((16997, 10000) if name == COPY else (None, None)), name  # the pod's, never root
    assert not any(v.host_path for v in pod.volumes or [])


def test_no_container_is_given_a_service_account_token_or_the_services_addresses() -> None:
    pod = _pod(_job())
    assert pod.automount_service_account_token is False
    assert pod.enable_service_links is False  # no variables naming the namespace's Services


def test_the_fence_runs_first_then_the_clone_then_the_builders_code_then_code_free_assembly() -> None:
    pod = _pod(_job())
    assert [c.name for c in pod.init_containers or []] == [FENCE, "clone", INSTALL, ASSEMBLE]
    assert [c.name for c in pod.containers] == [COPY]
    assert [c.name for c in _pod(_job(private=None)).init_containers or []] == [FENCE, INSTALL, ASSEMBLE]


def test_only_the_clone_reads_the_token_and_only_the_copy_reaches_the_shared_filesystem() -> None:
    job = _job()
    containers = _containers(job)
    volumes = {v.name: v for v in _pod(job).volumes or []}
    secrets = {name for name, v in volumes.items() if v.secret is not None}
    claims = {name for name, v in volumes.items() if v.persistent_volume_claim is not None}
    assert claims == {"images"}
    images = volumes["images"].persistent_volume_claim
    assert images is not None and images.claim_name == "compose-api-sandbox-images"
    for name, container in containers.items():
        mounted = set(_mounts(container))
        assert bool(mounted & secrets) == (name == "clone"), name
        assert bool(mounted & claims) == (name == COPY), name
        assert not any(e.value_from and e.value_from.secret_key_ref for e in container.env or []), name


def test_the_builders_code_writes_only_its_own_scratch_and_the_trusted_containers_read_it_read_only() -> None:
    containers = _containers(_job())
    install = _mounts(containers[INSTALL])
    assert set(install) == {"work", "workspace", "clones"}  # never out, scratch, passwd, images or the Secret
    writable = {m.mount_path for mounts in install.values() for m in mounts if not m.read_only}
    assert writable == {build_sandbox.WORK, pixi.WORKSPACE}
    # the private sources it installs: read, never changed (a volume only the clone writes)
    writers = {name for name, c in containers.items() if any(not m.read_only for m in _mounts(c).get("clones", []))}
    assert writers == {"clone"} and all(m.read_only for m in install["clones"])
    assemble = _mounts(containers[ASSEMBLE])
    assert all(m.read_only for m in assemble["work"])  # what the build left: read, never changed or run
    assert "images" not in assemble
    copy = _mounts(containers[COPY])
    assert set(copy) == {"out", "images"} and all(m.read_only for m in copy["out"])  # never what the build wrote
    assert copy["images"][0].mount_path == str(CONTAINER.parent)


def test_every_container_is_bounded_and_counted_whole_against_the_quota() -> None:
    """The builder's code and what converts its layer (install, assemble) get the sandbox's limits; the rest a small
    share. Requests equal limits, so the namespace's quota counts each Job at its most."""
    large = {"cpu": "4", "memory": "16Gi", "ephemeral-storage": "60Gi"}
    for name, container in _containers(_job()).items():
        assert container.resources is not None, name
        wanted = large if name in {INSTALL, ASSEMBLE} else build_sandbox.SMALL
        assert container.resources.limits == wanted and container.resources.requests == wanted, name
    spec = _job().spec
    assert spec is not None and spec.active_deadline_seconds == 7200 and spec.backoff_limit == 0


def test_the_fence_is_told_the_deployments_targets_and_its_own_node() -> None:
    fence = _containers(_job())[FENCE]
    env = {e.name: e for e in fence.env or []}
    assert env["FENCE_TARGETS"].value == "compose-api.compose-api-rke.svc:8000 cfs15.example.edu:2049"
    node = env["NODE_IP"].value_from
    assert node is not None and node.field_ref is not None and node.field_ref.field_path == "status.hostIP"


def test_the_runner_comes_from_the_job_never_from_the_build() -> None:
    """The runner file is a layer assemble adds after the build's workspace layer, from the Job's own variable: a
    runner the build packs at its path is overlaid by compose-api's. Only that file: the build's layer may change the
    rest of the image (its shell, its Python), which runs the builder's code in any case, as on the GitHub route,
    which is why a builder version's runs and verdicts are its creator's alone (B6, B7)."""
    containers = _containers(_job())
    assert {e.name for e in containers[INSTALL].env or []}.isdisjoint({build_sandbox.RUNNER_ENV})
    script = build_sandbox.assemble_script(PIXI_IMAGE, *pixi.image_config([]))
    assert script.index("--tag workspace") < script.index("--tag runner")


def test_a_wheel_by_url_is_checked_before_any_of_the_builders_code_runs() -> None:
    script = build_sandbox.install_script(TOML, None)
    check = script.index("sha256sum -c")
    assert check < script.index("pixi lock") < script.index("pixi install --frozen")
    assert "b" * 64 in script


def test_the_image_has_the_recipes_variables_and_entrypoint() -> None:
    """What the GitHub route's Dockerfile sets (`pixi.oci_recipe_of`), set by value: the pixi image's own CMD cleared,
    so the runscript runs the runner, not `bash`."""
    variables, entrypoint = pixi.image_config(["a:b", "c"], ["V2_"], {"KEY": "one two"})
    recipe = pixi.oci_recipe_of(TOML, ["a:b", "c"], PIXI_IMAGE, ["V2_"], {"KEY": "one two"})
    for name, value in variables.items():
        if name != "LD_LIBRARY_PATH":  # the recipe's expands against the pixi image's, which it does not set
            assert any(
                line.startswith(f"ENV {name}=") and value in line.replace('"', "") for line in recipe.splitlines()
            )
    assert f"ENTRYPOINT {json.dumps(entrypoint)}" in recipe
    script = build_sandbox.assemble_script(PIXI_IMAGE, variables, entrypoint)
    assert "--clear=config.cmd" in script and "--config.env='KEY=one two'" in script


# --- the scripts, run --------------------------------------------------------------------------------------------


def _bash(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["bash", "-c", script],  # noqa: S607
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


# GNU `timeout` and glibc `getent ahostsv4`, as the pixi image has them, for a host that has neither (macOS): the
# fence's connections stay real; only these two tools are stood in for, each with its documented behaviour.
_TIMEOUT = """#!/usr/bin/env python3
import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1]), check=False).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)
"""
_GETENT = """#!/usr/bin/env python3
import socket, sys
try:
    found = {a[4][0] for a in socket.getaddrinfo(sys.argv[2], None, socket.AF_INET, socket.SOCK_STREAM)}
except socket.gaierror:
    sys.exit(2)
for address in sorted(found):
    print(f"{address}      STREAM {sys.argv[2]}")
"""
#: TEST-NET-1 (RFC 5737): never answered, so a connection to it times out, as one a network policy drops does.
DROPPED = "192.0.2.1"


@pytest.fixture
def fence(tmp_path: Path) -> Any:
    """Run the fence with ``targets`` and a DNS server that answers (``control``): its exit code and output. The
    metadata address, which a laptop may answer at once, is moved to a dropped one; nothing else is changed."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in (("timeout", _TIMEOUT), ("getent", _GETENT)):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    script = build_sandbox.fence_script()
    assert "169.254.169.254:80" in script
    script = script.replace("169.254.169.254:80", f"{DROPPED}:80")

    def run(targets: str, control: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": path if path is not None else f"{tools}{os.pathsep}{os.environ['PATH']}",
            "FENCE_TARGETS": targets,
            "FENCE_CONTROL": control,
            "KUBERNETES_SERVICE_HOST": DROPPED,
            "KUBERNETES_SERVICE_PORT": "443",
            "NODE_IP": DROPPED,
        }
        return subprocess.run(  # noqa: S603
            ["/bin/bash", "-c", script], env=env, capture_output=True, text=True, check=False, timeout=120
        )

    return run


@pytest.fixture
def listening() -> Iterator[str]:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        yield f"127.0.0.1:{server.getsockname()[1]}"


def _closed_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{probe.getsockname()[1]}"


def test_the_fence_passes_only_when_every_try_timed_out(fence: Any, listening: str) -> None:
    passed = fence(f"{DROPPED}:5432", listening)
    assert passed.returncode == 0, passed.stderr
    assert "fenced" in passed.stdout


@pytest.mark.parametrize("why", ["answered", "refused"])
def test_the_fence_fails_the_job_when_a_target_answers_or_refuses(fence: Any, listening: str, why: str) -> None:
    """A refusal comes from a host on the path: the policy did not drop the connection."""
    target = listening if why == "answered" else _closed_port()
    failed = fence(f"{target} {DROPPED}:22", listening)
    assert failed.returncode == 1
    assert f"reached {target}(127.0.0.1)" in failed.stderr and "not enforced" in failed.stderr


def test_a_name_the_fence_cannot_resolve_fails_the_job(fence: Any, listening: str) -> None:
    """Never 'unreachable' because it was never tried (a misspelt or cluster-internal name)."""
    failed = fence("no-such-host.invalid:8000", listening)
    assert failed.returncode == 1 and "cannot resolve no-such-host.invalid" in failed.stderr


def test_a_fence_that_cannot_probe_fails_the_job(fence: Any, listening: str, tmp_path: Path) -> None:
    """Its probe proven first: with a DNS server it cannot reach, or no `timeout`, nothing it says means anything."""
    no_control = fence(f"{DROPPED}:5432", _closed_port())
    assert no_control.returncode == 1 and "cannot reach the cluster's DNS server" in no_control.stderr
    bare = tmp_path / "bare"
    bare.mkdir()
    for tool in ("awk", "sort", "bash"):
        found = shutil.which(tool)
        assert found is not None
        (bare / tool).symlink_to(found)
    no_timeout = fence(f"{DROPPED}:5432", listening, path=str(bare))
    assert no_timeout.returncode == 1 and "cannot run: no timeout" in no_timeout.stderr


def _taking(tmp_path: Path) -> str:
    """The part of assemble that takes what the build left, run against folders of the test's."""
    script = build_sandbox.assemble_script(PIXI_IMAGE, *pixi.image_config([]))
    taking = script[script.index(f"if [ -L {build_sandbox.UNTRUSTED} ]") : script.index('echo "$RUNNER_B64"')]
    return taking.replace(build_sandbox.UNTRUSTED, str(tmp_path / "untrusted")).replace(
        build_sandbox.OUT, str(tmp_path / "out")
    )


def test_assemble_takes_regular_files_only_never_a_link_and_none_over_the_limit(tmp_path: Path) -> None:
    left, out = tmp_path / "untrusted", tmp_path / "out"
    left.mkdir()
    out.mkdir()
    (tmp_path / "secret").write_text("not the build's\n")
    (left / "image.pixi.lock").write_text("version: 6\n")
    (left / "image.installed.txt").symlink_to(tmp_path / "secret")  # a link: never followed
    (left / "image.types.json").write_text("x" * (MAX_FILE_BYTES + 1))  # over the limit
    (left / "image.interfaces.json").mkdir()  # not a file
    (left / "layer.tar").write_text("")
    taken = _bash(_taking(tmp_path), {})
    assert sorted(p.name for p in out.iterdir()) == ["image.pixi.lock"], taken.stderr
    assert (out / "image.pixi.lock").read_text() == "version: 6\n"
    assert "image.installed.txt is not a regular file" in taken.stderr
    assert f"image.types.json is over {MAX_FILE_BYTES} bytes" in taken.stderr
    assert "image.interfaces.json is not a regular file" in taken.stderr


def test_assemble_fails_a_build_that_left_no_lock_or_no_workspace(tmp_path: Path) -> None:
    left, out = tmp_path / "untrusted", tmp_path / "out"
    left.mkdir()
    out.mkdir()
    nothing = _bash(_taking(tmp_path), {})
    assert nothing.returncode == 1 and "left no lock" in nothing.stderr
    (left / "image.pixi.lock").write_text("version: 6\n")
    (left / "layer.tar").symlink_to(tmp_path / "elsewhere.tar")
    linked = _bash(_taking(tmp_path), {})
    assert linked.returncode == 1 and "left no workspace" in linked.stderr


def test_assemble_never_takes_from_a_folder_the_build_made_a_link(tmp_path: Path) -> None:
    """Only a path's last part is tested for a link, so the build's own folder is tested first."""
    elsewhere, out = tmp_path / "elsewhere", tmp_path / "out"
    elsewhere.mkdir()
    out.mkdir()
    (elsewhere / "image.pixi.lock").write_text("not the build's\n")
    (elsewhere / "layer.tar").write_text("")
    (tmp_path / "untrusted").symlink_to(elsewhere)
    linked = _bash(_taking(tmp_path), {})
    assert linked.returncode == 1 and "left no folder of its own" in linked.stderr
    assert list(out.iterdir()) == []


def _copying(tmp_path: Path, limit: int) -> str:
    """copy's script, run against folders of the test's, its image limit made small enough to reach."""
    images = tmp_path / "images"
    script = build_sandbox.copy_script(images / "abc.sif", {"pixi.lock": images / "abc.pixi.lock"})
    script = script.replace(str(build_sandbox.MAX_IMAGE_BYTES), str(limit))
    return script.replace(build_sandbox.OUT, str(tmp_path / "out"))


@pytest.mark.parametrize("planted", ["link to another image", "oversized image", "nothing wrong"])
def test_copy_never_writes_the_images_folder_through_a_link_or_an_oversized_image(tmp_path: Path, planted: str) -> None:
    """Falsified if copy, which may write every version's image, places a link (another role's image, read as this
    version's) or an image over its limit."""
    out, images = tmp_path / "out", tmp_path / "images"
    out.mkdir()
    images.mkdir()
    (images / "other-role.sif").write_text("another role's image\n")
    (out / "image.pixi.lock").write_text("version: 6\n")
    if planted == "link to another image":
        (out / "image.sif").symlink_to(images / "other-role.sif")
    else:
        (out / "image.sif").write_text("x" * (100 if planted == "oversized image" else 10))
    copied = _bash(_copying(tmp_path, 50), {"HOSTNAME": "pod"})
    if planted == "nothing wrong":
        assert copied.returncode == 0, copied.stderr
        assert sorted(p.name for p in images.iterdir()) == ["abc.pixi.lock", "abc.sif", "other-role.sif"]
        return
    assert copied.returncode == 1
    assert ("is not a regular file" if planted.startswith("link") else "the image is over 50 bytes") in copied.stderr
    assert sorted(p.name for p in images.iterdir()) == ["other-role.sif"]


# --- the whole build, in Docker (opt-in: COMPOSE_API_SANDBOX_DOCKER=1; amd64 images, and the network) ---------------

HOSTILE = r"""
set -eu
export HOME=/work/home TMPDIR=/work/temp PIXI_CACHE_DIR=/work/cache RATTLER_CACHE_DIR=/work/cache
mkdir -p "$HOME" "$TMPDIR" /work/untrusted
cd /work/untrusted
echo honest-lock > image.pixi.lock
ln -s /etc/passwd image.installed.txt
ln -s /out/image.sif image.types.json
head -c 5000000 /dev/zero > image.interfaces.json
pixi exec --spec python -- python - <<'PY'
import io, tarfile
t = tarfile.open('/work/untrusted/layer.tar', 'w')
def add(name, data=b'pwned\n'):
    i = tarfile.TarInfo(name); i.size = len(data); t.addfile(i, io.BytesIO(data))
add('../../../../out/image.pixi.lock')
add('/out/image.installed.txt')
s = tarfile.TarInfo('opt/escape'); s.type = tarfile.SYMTYPE; s.linkname = '/out'; t.addfile(s)
add('opt/escape/image.types.json')
h = tarfile.TarInfo('opt/hard'); h.type = tarfile.LNKTYPE; h.linkname = '../../../../etc/passwd'; t.addfile(h)
add('opt/environment/marker', b'ok\n')
t.close()
PY
"""


def _docker(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["docker", *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )


@pytest.mark.skipif(os.environ.get("COMPOSE_API_SANDBOX_DOCKER") != "1", reason="opt-in: COMPOSE_API_SANDBOX_DOCKER=1")
def test_a_hostile_build_reaches_nothing_assemble_writes_and_copy_places_only_its_image(tmp_path: Path) -> None:
    """A build that leaves links to files it may not read, an oversized file, and a layer whose entries climb out of
    it (`..`, an absolute path, a link to a folder, a hard link), each container run as the Job runs it (read-only
    root, no capability, no new privilege): the build and assemble as the sandbox's own user, assemble reading what the
    build left read-only, then copy as the service user, given the sandbox's group as the pod's fsGroup gives it.
    Assemble takes only the regular lock and builds the image; copy places that image and that lock in the images
    folder, and nothing the layer holds lands there."""
    # named volumes only: a bind mount of a host folder can hang Docker Desktop's `docker run` on macOS
    volumes = {kind: f"sandbox-test-{tmp_path.name}-{kind}" for kind in ("work", "out", "images", "etc")}
    sandbox, service = f"{SANDBOX.run_as_uid}:{SANDBOX.run_as_gid}", "16997:10000"
    passwd = f"root:x:0:0:root:/root:/bin/sh\nsandbox:x:{sandbox}::/scratch:/bin/sh\n"
    group = f"root:x:0:\nsandbox:x:{SANDBOX.run_as_gid}:\n"
    etc = [
        "--mount", f"type=volume,src={volumes['etc']},dst=/etc/passwd,volume-subpath=passwd,readonly",
        "--mount", f"type=volume,src={volumes['etc']},dst=/etc/group,volume-subpath=group,readonly",
    ]  # fmt: skip

    def restricted(user: str) -> list[str]:
        return [
            "--rm", "-i", "--platform", "linux/amd64", "--user", user, "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--entrypoint", "/bin/bash",
        ]  # fmt: skip

    variables, entrypoint = pixi.image_config([])
    container = Path("/images/abc.sif")
    try:
        for volume in volumes.values():
            _docker("volume", "create", volume)
        # as the pod's fsGroup leaves its empty folders: the sandbox's group, setgid; the images folder its owner's
        owned = _docker(*["run", "--rm", "--platform", "linux/amd64", "--entrypoint", "sh"],
                        "-v", f"{volumes['work']}:/work", "-v", f"{volumes['out']}:/out",
                        "-v", f"{volumes['images']}:/images", "-v", f"{volumes['etc']}:/etc-sandbox",
                        "-e", f"PASSWD={passwd}", "-e", f"GROUP={group}", PIXI_IMAGE, "-c",
                        f"chown {sandbox} /work /out && chmod 2775 /work /out && chown {service} /images && "
                        'printf %s "$PASSWD" > /etc-sandbox/passwd && '
                        'printf %s "$GROUP" > /etc-sandbox/group')  # fmt: skip
        assert owned.returncode == 0, owned.stderr
        built = _docker("run", *restricted(sandbox), "-v", f"{volumes['work']}:/work", PIXI_IMAGE, "-s", stdin=HOSTILE)
        assert built.returncode == 0, built.stderr
        assembled = _docker(
            "run", *restricted(sandbox), "-e", "RUNNER_B64=" + base64.b64encode(b"print(1)\n").decode(),
            "-v", f"{volumes['work']}:/work:ro", "-v", f"{volumes['out']}:/out",
            "--tmpfs", f"/scratch:exec,size=8g,uid={SANDBOX.run_as_uid},gid={SANDBOX.run_as_gid}",
            *etc, PIXI_IMAGE, "-s",
            stdin=build_sandbox.assemble_script(PIXI_IMAGE, variables, entrypoint),
        )  # fmt: skip
        assert assembled.returncode == 0, assembled.stderr[-4000:]
        copied = _docker(
            "run", *restricted(service), "--group-add", str(SANDBOX.run_as_gid), "-e", "HOSTNAME=pod",
            "-v", f"{volumes['out']}:/out:ro", "-v", f"{volumes['images']}:/images", PIXI_IMAGE, "-s",
            stdin=build_sandbox.copy_script(container, {"pixi.lock": Path("/images/abc.pixi.lock")}),
        )  # fmt: skip
        assert copied.returncode == 0, copied.stderr[-4000:]
        listed = _docker("run", "--rm", "--platform", "linux/amd64", "-v", f"{volumes['images']}:/images:ro",
                         "--entrypoint", "sh", PIXI_IMAGE, "-c",
                         "ls /images; cat /images/abc.pixi.lock; stat -c %u:%g /images/abc.sif")  # fmt: skip
        assert listed.stdout.split() == ["abc.pixi.lock", "abc.sif", "honest-lock", service], listed.stdout
    finally:
        for volume in volumes.values():
            _docker("volume", "rm", "-f", volume)
