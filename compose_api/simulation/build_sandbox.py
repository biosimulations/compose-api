"""A builder version with a private entry, built in this cluster's sandbox (docs/plan-builder-versions.md, "Private
entries (step 3)", ``settings.private_builder_route = "sandbox"``).

The builder's code (what locking and installing run, and what reading the image back imports) runs in one container,
``install``, which is given nothing worth taking and no way to reach anything worth reaching:

- **no privilege:** every container of the Job runs as the sandbox's own user (never root, never the service user who
  owns the shared filesystem's images; ``copy`` alone runs as that owner, and runs nothing of the build), with no
  capability, no privilege escalation, the runtime's default seccomp profile and a read-only root filesystem; the
  namespace enforces PodSecurity `restricted`, so a pod that asks for more is refused at admission, and its quota
  bounds what all its builds hold at once;
- **no credential:** no service account token is mounted; the private repositories' token (a token of its own, for
  this Job alone, `source_credentials.fresh_token_for`) is mounted only in ``clone``, which runs git alone, and
  is revoked once the build has cloned (`environments/sandbox.py`);
- **no cluster network:** the namespace's NetworkPolicy lets the Job reach DNS and the public internet (the package
  indexes) only; ``fence`` proves it, before anything else runs: a Job that reaches the cluster's API, its own node,
  the metadata address or any of ``sandbox_fence_targets`` (or that cannot show it reaches none) fails there, so a
  cluster that does not enforce the policy never runs a builder's code;
- **no shared files:** nothing of the shared filesystem is mounted in it.

What ``install`` leaves (its workspace as a layer, the lock, the read-back) is data, read only by containers that run
none of it. ``assemble`` takes a file only if it is a regular file (never a link), under ``MAX_FILE_BYTES``, and makes
the image the way a pulled image is made: the layer appended to the pinned pixi image (OCI, `umoci`), then converted
to SIF by an unprivileged `apptainer build` from an OCI archive, which unpacks layers as it unpacks any registry
image's. ``copy`` places that image and those files in the images folder, the only part of the shared filesystem the
sandbox's claim reaches (``sandbox_images_claim``), at the path the version's simulator names: chosen by this service
before the Job exists, never by anything the build wrote.

Proven before it was written (docs/plan-builder-versions.md, "Sandbox: what was proven"): the image built this way
runs under the cluster's Apptainer, and the fence fails a Job whose namespace has no policy.
"""

from __future__ import annotations

import base64
import shlex
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING

from compose_api.config import Settings
from compose_api.environments import pixi
from compose_api.simulation.build_k8s import (
    BUILD_GIT_MOUNT,
    DESCRIBE_ENV,
    GIT_SPEC,
    INSPECTIONS,
    LABEL,
    BuildSite,
    Inspection,
    PrivateBuild,
    _clone_container,
    _credentials,
    publish_script,
    readings_script,
)
from compose_api.simulation.hpc_utils import get_image_inspection_file

if TYPE_CHECKING:
    from kubernetes.client import V1Container, V1Job, V1ResourceRequirements, V1SecurityContext, V1VolumeMount

FENCE, INSTALL, ASSEMBLE, COPY = "fence", "install", "assemble", "copy"
WORK = "/work"  # the install container's, where it leaves what it made (UNTRUSTED); read-only in assemble
UNTRUSTED = f"{WORK}/untrusted"
OUT = "/out"  # written by assemble alone; all copy reads
SCRATCH = "/scratch"  # assemble's own
#: the files the build leaves for this service beside its image: the read-back and the lock it claims
LOCK_KIND = "pixi.lock"
TAKEN = (*INSPECTIONS, LOCK_KIND)
#: the most any one of them may be: a report's whole limit (environments/builder.py, MAX_REPORT_BYTES)
#: The largest image ``copy`` places in the images folder, which holds every version's image.
MAX_IMAGE_BYTES = 20 * 1024**3
#: What the containers that run no build step need (the fence, the clone, the copy).
SMALL = {"cpu": "500m", "memory": "512Mi", "ephemeral-storage": "1Gi"}
MAX_FILE_BYTES = 4 * 1024 * 1024
#: the tools assemble runs, from conda-forge, at the versions proven (docs/plan/sandbox-build spikes, 2026-12-08)
ASSEMBLY_TOOLS = ("skopeo==1.25.2", "umoci==0.6.0", "apptainer==1.6.0")
#: the variable naming the node the pod runs on (the downward API's status.hostIP): its kubelet is fenced off too
NODE_IP_ENV = "NODE_IP"
FENCE_TARGETS_ENV = "FENCE_TARGETS"
#: The address the fence must reach before it probes anything (only a test sets it: the pod's DNS server by default).
FENCE_CONTROL_ENV = "FENCE_CONTROL"
RUNNER_ENV = "RUNNER_B64"
PIXI_TOML_ENV = "PIXI_TOML_B64"


@dataclass(frozen=True)
class SandboxSite:
    """Where a sandbox build runs, besides what every build shares (`BuildSite`: the service user and its groups, the
    Apptainer image, the deadline): its namespace, what it must not reach, its passwd file, the claim on the images
    folder and the untrusted container's resources."""

    namespace: str
    run_as_uid: int
    run_as_gid: int
    fence_targets: tuple[str, ...]
    passwd_configmap: str
    images_claim: str
    cpu: str
    memory: str
    ephemeral_storage: str

    @classmethod
    def from_settings(cls, s: Settings) -> SandboxSite:
        return cls(
            namespace=s.sandbox_k8s_namespace,
            run_as_uid=s.sandbox_run_as_uid,
            run_as_gid=s.sandbox_run_as_gid,
            fence_targets=tuple(t.strip() for t in s.sandbox_fence_targets.split(",") if t.strip()),
            passwd_configmap=s.sandbox_passwd_configmap,
            images_claim=s.sandbox_images_claim,
            cpu=s.sandbox_cpu,
            memory=s.sandbox_memory,
            ephemeral_storage=s.sandbox_ephemeral_storage,
        )


def fence_script() -> str:
    """Before anything else runs: each target tried for 3 seconds at every IPv4 address its name has; the Job passes
    only if every try timed out, as a dropped connection does. A target reached, refused (which a host on the path
    answers), or whose name does not resolve fails the Job, naming it, and so does a fence that cannot probe at all:
    the cluster's DNS server (the one address the policy lets it reach, ``FENCE_CONTROL_ENV`` in a test) must answer
    first, and `timeout` and `getent` must exist. The targets are the deployment's (``FENCE_TARGETS_ENV``), the
    cluster's API, the pod's own node's kubelet, and the metadata address. Only bash, `timeout`, `getent`, `awk`."""
    return dedent(f"""\
        set -u
        refuse() {{ echo "the sandbox's fence $1" >&2; exit 1; }}
        for tool in timeout getent awk sort; do
          command -v "$tool" >/dev/null || refuse "cannot run: no $tool"
        done
        probe() {{ timeout 3 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; echo $?; }}
        control="${{{FENCE_CONTROL_ENV}:-$(awk '/^nameserver/ {{print $2 ":53"; exit}}' /etc/resolv.conf)}}"
        [ -n "$control" ] && [ "$(probe "${{control%:*}}" "${{control##*:}}")" = 0 ] ||
          refuse "cannot reach the cluster's DNS server (${{control:-none}}), so its probes would prove nothing"
        targets="${{{FENCE_TARGETS_ENV}}} ${{KUBERNETES_SERVICE_HOST}}:${{KUBERNETES_SERVICE_PORT}} \\
          ${{{NODE_IP_ENV}}}:10250 169.254.169.254:80"
        reached=""
        for target in $targets; do
          host="${{target%:*}}" port="${{target##*:}}"
          addresses="$(getent ahostsv4 "$host" | awk '{{print $1}}' | sort -u)"
          [ -n "$addresses" ] || refuse "cannot resolve $host, so it cannot say $target is unreachable"
          for address in $addresses; do
            [ "$(probe "$address" "$port")" = 124 ] || reached="$reached $target($address)"
          done
        done
        if [ -n "$reached" ]; then
          echo "the sandbox's network policy is not enforced here: this build reached$reached" >&2
          exit 1
        fi
        echo "fenced: none of $targets is reachable"
        """)


def _url_checks(toml: str) -> str:
    """Each wheel the workspace installs by URL fetched and checked against its entry's sha256 before anything of the
    builder's runs (`pixi.workspace_url_wheels`): pixi checks no hash of its own for one. curl from conda-forge."""
    lines = []
    for url, sha256 in pixi.workspace_url_wheels(toml):
        quoted = shlex.quote(url)
        lines += [
            f"pixi exec --spec curl -- curl -fsSL {quoted} -o {WORK}/url.whl",
            f"echo {shlex.quote(f'{sha256}  {WORK}/url.whl')} | sha256sum -c - "
            f"|| {{ echo {shlex.quote(f'sha256 mismatch: {url}')} >&2; exit 1; }}",
            f"rm -f {WORK}/url.whl",
        ]
    return "".join(f"{line}\n" for line in lines)


def install_script(toml: str, inspection: Inspection | None) -> str:
    """UNTRUSTED, the builder's code: lock the workspace (the Job carries its pixi.toml), install exactly that lock
    into the image's own workspace folder (so the environment's paths are the image's), write its activation, read
    the environment back as a built image is read (``readings_script``, with the environment's own Python), and pack
    the workspace as a layer. Everything it leaves is in ``UNTRUSTED``, for assemble to check."""
    head = dedent(f"""\
        set -eu
        export HOME={WORK}/home PIXI_CACHE_DIR={WORK}/cache RATTLER_CACHE_DIR={WORK}/cache UV_CACHE_DIR={WORK}/uv \\
          TMPDIR={WORK}/temp
        mkdir -p "$HOME" "$TMPDIR" {UNTRUSTED} {WORK}/scripts
        cd {pixi.WORKSPACE}
        echo "${PIXI_TOML_ENV}" | base64 -d > {pixi.TOML_FILE}
        """)
    install = dedent(f"""\
        pixi exec --spec {GIT_SPEC} -- pixi lock
        pixi exec --spec {GIT_SPEC} -- pixi install --frozen
        pixi shell-hook --frozen > {pixi.SHELL_HOOK}
        cp {pixi.LOCK_FILE} {UNTRUSTED}/image.{LOCK_KIND}
        """)
    readings = ""
    if inspection is not None:
        readings = readings_script(
            inspection, run=shlex.join(inspection.python), scripts=f"{WORK}/scripts", out=f"{UNTRUSTED}/image."
        )
    pack = f"tar -C / --owner=0 --group=0 --numeric-owner -cf {UNTRUSTED}/layer.tar {pixi.WORKSPACE.lstrip('/')}\n"
    return head + _url_checks(toml) + install + readings + pack


def assemble_script(pixi_image: str, variables: dict[str, str], entrypoint: list[str]) -> str:
    """TRUSTED, runs none of the build's code: take what ``install`` left, each a regular file under
    ``MAX_FILE_BYTES`` (a link is never followed), then the image: the pinned pixi image, the build's workspace as a
    layer, compose-api's runner as a layer of its own (from the Job, never from the build), the image's variables and
    entrypoint (`pixi.image_config`), converted to SIF unprivileged."""
    configured = " ".join([
        *(f"--config.env={shlex.quote(f'{name}={value}')}" for name, value in variables.items()),
        *(f"--config.entrypoint={shlex.quote(part)}" for part in entrypoint),
    ])
    tools = " ".join(f"--spec {shlex.quote(tool)}" for tool in ASSEMBLY_TOOLS)
    taken = " ".join(f"image.{kind}" for kind in TAKEN)
    runner_dir = str(Path(pixi.RUNNER).parent).lstrip("/")
    return dedent(f"""\
        set -eu
        export HOME={SCRATCH}/home TMPDIR={SCRATCH}/temp APPTAINER_TMPDIR={SCRATCH}/temp \\
          APPTAINER_CACHEDIR={SCRATCH}/apptainer PIXI_CACHE_DIR={SCRATCH}/cache RATTLER_CACHE_DIR={SCRATCH}/cache
        mkdir -p "$HOME" "$TMPDIR" "$APPTAINER_CACHEDIR" {SCRATCH}/runner/{runner_dir}
        if [ -L {UNTRUSTED} ] || [ ! -d {UNTRUSTED} ]; then echo "the build left no folder of its own" >&2; exit 1; fi
        for name in {taken}; do
          source="{UNTRUSTED}/$name"
          if [ -L "$source" ] || [ ! -f "$source" ]; then
            echo "not taken: $name is not a regular file" >&2; continue
          fi
          if [ "$(wc -c < "$source")" -gt {MAX_FILE_BYTES} ]; then
            echo "not taken: $name is over {MAX_FILE_BYTES} bytes" >&2; continue
          fi
          cp -P "$source" "{OUT}/$name"
        done
        [ -f {OUT}/image.{LOCK_KIND} ] || {{ echo "the build left no lock" >&2; exit 1; }}
        layer={UNTRUSTED}/layer.tar
        if [ -L "$layer" ] || [ ! -f "$layer" ]; then echo "the build left no workspace" >&2; exit 1; fi
        echo "${RUNNER_ENV}" | base64 -d > {SCRATCH}/runner{pixi.RUNNER}
        chmod 0755 {SCRATCH}/runner/{runner_dir} && chmod 0644 {SCRATCH}/runner{pixi.RUNNER}
        tar -C {SCRATCH}/runner --owner=0 --group=0 --numeric-owner -cf {SCRATCH}/runner.tar {runner_dir.split("/")[0]}
        echo '{{"default":[{{"type":"insecureAcceptAnything"}}]}}' > {SCRATCH}/policy.json
        printf 'unqualified-search-registries = []\\n' > {SCRATCH}/registries.conf
        cat > {SCRATCH}/assemble.sh <<'COMPOSE_API_ASSEMBLE'
        skopeo="skopeo --policy {SCRATCH}/policy.json --registries-conf {SCRATCH}/registries.conf"
        $skopeo copy --tmpdir {SCRATCH}/temp {shlex.quote(f"docker://{pixi_image}")} oci:{SCRATCH}/oci:base
        umoci raw add-layer --image {SCRATCH}/oci:base --tag workspace "$1"
        umoci raw add-layer --image {SCRATCH}/oci:workspace --tag runner {SCRATCH}/runner.tar
        umoci config --image {SCRATCH}/oci:runner --tag image --clear=config.cmd {configured}
        $skopeo copy --tmpdir {SCRATCH}/temp oci:{SCRATCH}/oci:image oci-archive:{SCRATCH}/image.tar
        apptainer build {OUT}/image.sif oci-archive:{SCRATCH}/image.tar
        COMPOSE_API_ASSEMBLE
        pixi exec {tools} -- bash -eu {SCRATCH}/assemble.sh "$layer"
        ls -la {OUT}
        """)


def copy_script(container: Path, inspections: dict[str, Path]) -> str:
    """TRUSTED: refuse an output that is not what ``assemble`` makes (a link, or an image over ``MAX_IMAGE_BYTES``),
    then publish it as any build's is (`build_k8s.publish_script`). ``assemble`` runs none of the build's code; this
    holds even if a flaw in what it unpacks with let the build reach it, so the images folder, which holds every
    version's image, is never written through a link."""
    return dedent(f"""\
        set -eu
        for file in {OUT}/*; do
          if [ -L "$file" ] || [ ! -f "$file" ]; then echo "not placed: $file is not a regular file" >&2; exit 1; fi
        done
        if [ "$(wc -c < {OUT}/image.sif)" -gt {MAX_IMAGE_BYTES} ]; then
          echo "not placed: the image is over {MAX_IMAGE_BYTES} bytes" >&2; exit 1
        fi
        """) + publish_script(container, inspections, source=OUT)


def _bounded(limits: dict[str, str]) -> V1ResourceRequirements:
    """Requests equal to limits: every container is counted, whole, against the namespace's quota."""
    from kubernetes import client as k8s

    return k8s.V1ResourceRequirements(requests=dict(limits), limits=dict(limits))


def _restricted(as_user: tuple[int, int] | None = None, read_only: bool = True) -> V1SecurityContext:
    """Every sandbox container's: PodSecurity `restricted`, and a read-only root filesystem; ``as_user`` (uid, gid) in
    place of the pod's sandbox user."""
    from kubernetes import client as k8s

    uid, gid = as_user or (None, None)
    return k8s.V1SecurityContext(
        run_as_user=uid,
        run_as_group=gid,
        privileged=False,
        allow_privilege_escalation=False,
        read_only_root_filesystem=read_only,
        capabilities=k8s.V1Capabilities(drop=["ALL"]),
    )


def sandbox_job(
    name: str,
    site: BuildSite,
    sandbox: SandboxSite,
    *,
    pixi_image: str,
    toml: str,
    runner: str,
    variables: dict[str, str],
    entrypoint: list[str],
    container: Path,
    inspection: Inspection | None,
    private: PrivateBuild | None,
) -> V1Job:
    """The sandbox build Job, as a value (what a test reads): ``fence``, then (with ``private``) ``clone``, then
    ``install`` (the builder's code), then ``assemble``, then ``copy``, which places the image at ``container`` and
    the read-back and lock beside it (``get_image_inspection_file``)."""
    from kubernetes import client as k8s

    def mount(volume: str, path: str, *, read_only: bool = False, sub_path: str | None = None) -> V1VolumeMount:
        return k8s.V1VolumeMount(name=volume, mount_path=path, read_only=read_only, sub_path=sub_path)

    def empty(volume: str) -> k8s.V1Volume:
        return k8s.V1Volume(name=volume, empty_dir=k8s.V1EmptyDirVolumeSource())

    stem = container.name.removesuffix(".sif")
    targets = {kind: get_image_inspection_file(stem, kind) for kind in TAKEN}
    node_ip = k8s.V1EnvVar(
        name=NODE_IP_ENV, value_from=k8s.V1EnvVarSource(field_ref=k8s.V1ObjectFieldSelector(field_path="status.hostIP"))
    )
    fence = k8s.V1Container(
        name=FENCE,
        image=pixi_image,
        command=["/bin/bash", "-c", fence_script()],
        env=[k8s.V1EnvVar(name=FENCE_TARGETS_ENV, value=" ".join(sandbox.fence_targets)), node_ip],
        security_context=_restricted(),
        resources=_bounded(SMALL),
    )
    install_env = [
        k8s.V1EnvVar(name=PIXI_TOML_ENV, value=base64.b64encode(toml.encode()).decode()),
        *(k8s.V1EnvVar(name=n, value=v) for n, v in variables.items()),  # read back as the image runs
    ]
    if inspection is not None and inspection.describe_script is not None:
        encoded = base64.b64encode(inspection.describe_script.encode()).decode()
        install_env.append(k8s.V1EnvVar(name=DESCRIBE_ENV, value=encoded))
    install_mounts = [mount("work", WORK), mount("workspace", pixi.WORKSPACE)]
    if private is not None:  # the clones, read-only, where its gitconfig sends git (`build_gitconfig`)
        install_env.append(k8s.V1EnvVar(name="GIT_CONFIG_GLOBAL", value=f"{BUILD_GIT_MOUNT}/gitconfig"))
        install_mounts.append(mount("clones", BUILD_GIT_MOUNT, read_only=True, sub_path="git"))
    limits = {"cpu": sandbox.cpu, "memory": sandbox.memory, "ephemeral-storage": sandbox.ephemeral_storage}
    large = _bounded(limits)
    install = k8s.V1Container(
        name=INSTALL,
        image=pixi_image,
        command=["/bin/bash", "-c", install_script(toml, inspection)],
        env=install_env,
        security_context=_restricted(),
        resources=large,
        volume_mounts=install_mounts,
    )
    passwd = k8s.V1ConfigMapVolumeSource(name=sandbox.passwd_configmap)
    assemble = k8s.V1Container(
        name=ASSEMBLE,
        image=pixi_image,
        command=["/bin/bash", "-c", assemble_script(pixi_image, variables, entrypoint)],
        env=[k8s.V1EnvVar(name=RUNNER_ENV, value=base64.b64encode(runner.encode()).decode())],
        security_context=_restricted(),
        resources=large,
        volume_mounts=[
            mount("work", WORK, read_only=True),
            mount("out", OUT),
            mount("scratch", SCRATCH),
            mount("passwd", "/etc/passwd", read_only=True, sub_path="passwd"),
            mount("passwd", "/etc/group", read_only=True, sub_path="group"),
        ],
    )
    copy = k8s.V1Container(
        name=COPY,
        image=site.image,
        command=["/bin/bash", "-c", copy_script(container, targets)],
        resources=_bounded(SMALL),
        security_context=_restricted(as_user=(site.run_as_uid, site.run_as_gid)),  # the images folder's owner
        volume_mounts=[mount("out", OUT, read_only=True), mount("images", str(container.parent))],
    )
    init: list[V1Container] = [fence]
    volumes = [
        empty("work"),
        empty("workspace"),
        empty("out"),
        empty("scratch"),
        k8s.V1Volume(name="passwd", config_map=passwd),
        k8s.V1Volume(
            name="images",
            persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name=sandbox.images_claim),
        ),
    ]
    if private is not None:
        # the clones in a volume of their own, which only the clone writes: the builder's code reads them, never
        # changes them for the build that reads them next
        clone = _clone_container(name, site, private, mount("clones", WORK))
        clone.security_context = _restricted()
        clone.resources = _bounded(SMALL)
        init.append(clone)
        volumes.extend([empty("clones"), _credentials(name)[0]])
    labels = {"app": LABEL, "compose-api-build": name}
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(name=name, labels=labels),
        spec=k8s.V1JobSpec(
            backoff_limit=0,
            ttl_seconds_after_finished=86400,
            active_deadline_seconds=site.timeout_seconds,
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(labels=labels),
                spec=k8s.V1PodSpec(
                    restart_policy="Never",
                    automount_service_account_token=False,
                    enable_service_links=False,
                    # the sandbox's own user, never the service user, and none of its groups
                    security_context=k8s.V1PodSecurityContext(
                        run_as_user=sandbox.run_as_uid,
                        run_as_group=sandbox.run_as_gid,
                        run_as_non_root=True,
                        fs_group=sandbox.run_as_gid,
                        seccomp_profile=k8s.V1SeccompProfile(type="RuntimeDefault"),
                    ),
                    init_containers=[*init, install, assemble],
                    containers=[copy],
                    volumes=volumes,
                ),
            ),
        ),
    )
