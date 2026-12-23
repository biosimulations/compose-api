"""Container builds as Kubernetes Jobs (`settings.build_backend = "k8s"`): the shared image (and any definition this
service builds) made where building is possible, then placed on the filesystem the SLURM nodes read.

Why: the SLURM build (`simulation_service.build_container`) runs `singularity build --fakeroot` on a build node, and the
service user has no subordinate id range there (`FATAL: could not use fakeroot: no mapping entry found in /etc/subuid
for svc_compose`, simulator 283, 2026-10-13). A definition with a `%post` needs mount namespaces to build, so the build
runs as root in a **privileged init container** that sees only scratch space, the definition handed to it in the Job
itself (an environment variable); the **unprivileged main container**, running as the service user with the shared
filesystem writable, copies the image into place. The privileged process never writes the filesystem the SLURM nodes
read, and the writer is the user whose files they are. Init containers run to completion in order, so a failed build
fails the pod and the Job.

The privileged container mounts nothing of the shared filesystem: a definition file there may be owned by another user
(the SLURM path wrote them over SSH; simulation 4580 failed rewriting one), and root on a shared filesystem is squashed
anyway. Only the copy mounts the claim, at the path the SLURM nodes read it at, so the image lands at the path the SLURM
job script uses. The build is a run like any other (docs/plan-environment-builds.md, E1, E2): backend `k8s`, external id
the Job's name, its status updated by the job monitor through `K8sPoller`; the handler records the image it leaves.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import gzip
import hashlib
import io
import logging
import re
import shlex
import tarfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import TYPE_CHECKING, Any

from compose_api.common.hpc.models import SlurmJob
from compose_api.config import SCRATCH_CAP_FACTOR, Settings, get_settings
from compose_api.db.services.hpc_db import HPCDatabaseService
from compose_api.environments.artifact_extract import LINE_PREFIX, STAGED_ZIP
from compose_api.environments.source_credentials import PrivateSource, private_sources, token_for
from compose_api.registry import config_scan
from compose_api.simulation.builds import BuildFailedError, wait_for_run
from compose_api.simulation.hpc_utils import get_image_inspection_file, get_slurm_singularity_container_file
from compose_api.simulation.models import EnvironmentVersion, HpcRun, JobType, SimulatorVersion
from compose_api.simulation.prebuilt import is_archive_definition

if TYPE_CHECKING:
    from kubernetes.client import (
        V1Container,
        V1EnvVar,
        V1Job,
        V1ResourceRequirements,
        V1Secret,
        V1Volume,
        V1VolumeMount,
    )

logger = logging.getLogger(__name__)

WORK_DIR = "/work"
SCRATCH_DIR = "/scratch"  # an inspection Job's only writable volume
LABEL = "compose-api-build"


@dataclass(frozen=True)
class BuildSite:
    """Where a build Job runs and whom it writes as: the Apptainer image, the claim on the shared filesystem and
    where it is mounted (the path the SLURM nodes read it at), and the service user."""

    namespace: str
    image: str
    pvc_claim: str
    pvc_mount_path: str
    pvc_sub_path: str
    run_as_uid: int
    run_as_gid: int
    supplemental_groups: tuple[int, ...]
    timeout_seconds: int
    ephemeral_storage: str = ""

    @classmethod
    def from_settings(cls, s: Settings) -> BuildSite:
        if not s.build_k8s_pvc_claim or not s.build_k8s_pvc_mount_path:
            raise ValueError("build_backend=k8s needs build_k8s_pvc_claim and build_k8s_pvc_mount_path")
        groups = tuple(int(g) for g in s.build_k8s_supplemental_groups.replace(" ", "").split(",") if g)
        return cls(
            namespace=s.build_k8s_namespace,
            image=s.build_k8s_image,
            pvc_claim=s.build_k8s_pvc_claim,
            pvc_mount_path=s.build_k8s_pvc_mount_path,
            pvc_sub_path=s.build_k8s_pvc_sub_path,
            run_as_uid=s.build_k8s_run_as_uid,
            run_as_gid=s.build_k8s_run_as_gid,
            supplemental_groups=groups,
            timeout_seconds=s.build_k8s_timeout_seconds,
            ephemeral_storage=s.build_k8s_ephemeral_storage,
        )


# The definition, gzipped then base64: one environment string may not exceed 128 KiB (Linux's MAX_ARG_STRLEN), and a
# composed version's definition carries its whole pixi.lock (registry_env's: 177 KB as base64, 50 KB gzipped first).
DEFINITION_ENV = "CONTAINER_DEFINITION_GZ_B64"
DESCRIBE_ENV = "DESCRIBE_SCRIPT_B64"
#: what a build reads from the image it made, by file kind (docs/plan-environment-versions.md, V7)
INSPECTIONS = ("installed.txt", "interfaces.json", "types.json")

# The Python distributions an image holds, read with its own interpreter (standard library only).
_INSTALLED = """\
import importlib.metadata as m
names = {f"{d.metadata['Name']}=={d.version}" for d in m.distributions() if d.metadata['Name']}
print("\\n".join(sorted(names, key=str.lower)))
"""


def _source_scan() -> str:
    """``registry/config_scan.py`` as a script: the image's own Python scans the source it installed."""
    return Path(config_scan.__file__).read_text()


# When the scan itself does not run (out of memory, say), every root is recorded as unscanned, never as clean.
_SCAN_FAILED = """\
import json, sys
manifest = json.load(sys.stdin)
detail = "the source scan did not run"
manifest["source_findings"] = [{"component": r, "check": "source-unscannable", "detail": detail} for r in sys.argv[1:]]
json.dump(manifest, sys.stdout)
"""


# The type tables the image's runner registers (COMPOSE_RUNNER_TYPES, a composed image's), as JSON: what the generic
# compliance checks resolve type names with (environments/compliance.py). {} for an image that names none.
_TYPES = """\
import importlib, json, os
tables = {}
for name in filter(None, (n.strip() for n in os.environ.get("COMPOSE_RUNNER_TYPES", "").split(","))):
    module, _, attribute = name.partition(":")
    tables.update(getattr(importlib.import_module(module), attribute or "standard_types"))
print(json.dumps(tables, default=str))
"""


@dataclass(frozen=True)
class Inspection:
    """Reading back an environment version's image once it is built: its environment's Python (the command that
    enters it), the module roots to describe and the label the manifest carries, and the describe script itself
    (process-bigraph-lang's, standard library only; None reads the installed packages only)."""

    python: tuple[str, ...]
    roots: tuple[str, ...]
    environment: str
    label: str
    describe_script: str | None = None


def inspect_script(inspection: Inspection) -> str:
    """PRIVILEGED, after the build: the image run with its own Python, to list what it installed and describe its
    process interfaces. Best effort: a failure leaves that file out and never fails the build."""
    python = shlex.join(inspection.python)
    run = f"apptainer exec --bind {WORK_DIR} {WORK_DIR}/image.sif {python}"
    return readings_script(inspection, run=run, scripts=WORK_DIR, out=f"{WORK_DIR}/image.")


def _or_drop(path: str) -> str:
    """What follows a source scan of which neither the scan nor its fallback answered. Enforced, the interfaces are
    dropped, so none are judged as scanned; report only, they stay as described, for the other checks."""
    return f"; else rm -f {path}" if config_scan.ENFORCED else ""


def readings_script(inspection: Inspection, *, run: str, scripts: str, out: str) -> str:
    """The readings of an image just built (``inspect_script``'s, and a builder run's, environments/builder.py): each
    of ``INSPECTIONS`` written to ``out`` + its name by a Python file written to ``scripts``, which ``run`` runs with
    the image's own Python; the interfaces only when ``DESCRIBE_ENV`` holds the describe script (base64)."""
    describe = shlex.join([*inspection.roots, "--env-name", inspection.environment, "--image", inspection.label])
    roots = shlex.join(inspection.roots)
    failed = shlex.quote(_SCAN_FAILED)
    return (
        dedent(f"""\
        cat > {scripts}/installed.py <<'COMPOSE_API_INSTALLED'
        {{installed}}COMPOSE_API_INSTALLED
        {run} {scripts}/installed.py > {out}installed.txt \\
          || {{ echo "could not list the installed packages" >&2; rm -f {out}installed.txt; }}
        cat > {scripts}/type_tables.py <<'COMPOSE_API_TYPES'
        {{types}}COMPOSE_API_TYPES
        {run} {scripts}/type_tables.py > {out}types.json \\
          || {{ echo "could not read the type tables" >&2; rm -f {out}types.json; }}
        if [ -n "${{{DESCRIBE_ENV}:-}}" ]; then
          echo "${DESCRIBE_ENV}" | base64 -d > {scripts}/describe_env.py
          {run} {scripts}/describe_env.py {describe} > {out}interfaces.json \\
            || {{ echo "could not describe the interfaces" >&2; rm -f {out}interfaces.json; }}
        fi
        if [ -f {out}interfaces.json ]; then
        cat > {scripts}/source_scan.py <<'COMPOSE_API_SCAN'
        {{scan}}COMPOSE_API_SCAN
          if {run} {scripts}/source_scan.py {roots} < {out}interfaces.json > {scripts}/scanned.json \\
              && [ -s {scripts}/scanned.json ] \\
            || {{ echo "could not scan the source" >&2
                 {run} -c {{failed}} {roots} < {out}interfaces.json > {scripts}/scanned.json \\
                   && [ -s {scripts}/scanned.json ]; }}
          then mv {scripts}/scanned.json {out}interfaces.json{{unscanned}}; fi
          rm -f {scripts}/scanned.json
        fi
        """)
        .replace("{installed}", _INSTALLED)
        .replace("{types}", _TYPES)
        .replace("{scan}", _source_scan())
        .replace("{failed}", failed)
        .replace("{unscanned}", _or_drop(f"{out}interfaces.json"))
    )


INSPECT_CONTAINER = "inspect"
INSPECT_MARKER = "===compose-api-inspection"
INSTALLED_ENV = "INSTALLED_SCRIPT_B64"
SOURCE_SCAN_ENV = "SOURCE_SCAN_SCRIPT_B64"
SCAN_FAILED_ENV = "SOURCE_SCAN_FAILED_SCRIPT"


def prebuilt_inspect_script(inspection: Inspection) -> str:
    """Inside a prebuilt image, unprivileged, with nothing mounted but scratch: the same two readings as a build's
    (``inspect_script``), printed between markers, since a log is all such a Job leaves. Best effort, as there."""
    python = shlex.join(inspection.python)
    describe = shlex.join([*inspection.roots, "--env-name", inspection.environment, "--image", inspection.label])
    roots = shlex.join(inspection.roots)
    return dedent(f"""\
        cd {SCRATCH_DIR}
        echo "${INSTALLED_ENV}" | base64 -d > installed.py
        {python} {SCRATCH_DIR}/installed.py > installed.txt 2> installed.err || rm -f installed.txt
        if [ -n "${{{DESCRIBE_ENV}:-}}" ]; then
          echo "${DESCRIBE_ENV}" | base64 -d > describe_env.py
          {python} {SCRATCH_DIR}/describe_env.py {describe} > interfaces.json 2> interfaces.err || rm -f interfaces.json
        fi
        if [ -f interfaces.json ]; then
          echo "${SOURCE_SCAN_ENV}" | base64 -d > source_scan.py
          echo "${SCAN_FAILED_ENV}" | base64 -d > scan_failed.py
          if {python} {SCRATCH_DIR}/source_scan.py {roots} < interfaces.json > scanned.json 2> scan.err \\
              && [ -s scanned.json ] \\
            || {{ {python} {SCRATCH_DIR}/scan_failed.py {roots} < interfaces.json > scanned.json 2>> scan.err \\
                 && [ -s scanned.json ]; }}
          then mv scanned.json interfaces.json{_or_drop("interfaces.json")}; fi
        fi
        for kind in {" ".join(INSPECTIONS)}; do
          if [ -f "$kind" ]; then echo "{INSPECT_MARKER} $kind"; cat "$kind"; echo; fi
        done
        echo "{INSPECT_MARKER} end"
        cat installed.err interfaces.err scan.err 2>/dev/null | tail -20 >&2 || true
        """)


def read_inspection_log(log: str) -> dict[str, str]:
    """The files ``prebuilt_inspect_script`` printed, by kind; only those it reached the end of."""
    found: dict[str, str] = {}
    kind: str | None = None
    lines: list[str] = []
    for line in log.splitlines():
        if line.startswith(INSPECT_MARKER + " "):
            if kind is not None:
                found[kind] = "\n".join(lines).rstrip("\n") + "\n"
            kind, lines = line.removeprefix(INSPECT_MARKER + " ").strip(), []
            if kind == "end":
                return found
        elif kind is not None:
            lines.append(line)
    return {}  # cut off before the end: nothing is trusted


def inspection_job(name: str, site: BuildSite, image: str, inspection: Inspection) -> V1Job:
    """A Job that runs a prebuilt image to read it back: unprivileged, as the service user, no service account token,
    nothing mounted but scratch (the image is an owner's; it is trusted to run documents, nothing more)."""
    env = {
        INSTALLED_ENV: base64.b64encode(_INSTALLED.encode()).decode(),
        SOURCE_SCAN_ENV: base64.b64encode(_source_scan().encode()).decode(),
        SCAN_FAILED_ENV: base64.b64encode(_SCAN_FAILED.encode()).decode(),
    }
    if inspection.describe_script is not None:
        env[DESCRIBE_ENV] = base64.b64encode(inspection.describe_script.encode()).decode()
    return _scratch_job(name, site, image, prebuilt_inspect_script(inspection), env, deadline_seconds=900)


CREDENTIALS_DIR = "/run/compose-git"
CREDENTIALS_VOLUME = "git-credentials"
# What a Job's git reads when it fetches private repositories (GIT_CONFIG_GLOBAL): a credential helper that answers
# `get` only, from the mounted file, so git never tries to store or erase a credential in the read-only mount.
GITCONFIG = (
    '[credential "https://github.com"]\n'
    f'\thelper = "!f() {{ if [ \\"$1\\" = get ]; then cat {CREDENTIALS_DIR}/credentials; fi; }}; f"\n'
)


def credentials_secret(name: str, uid: str, token: str) -> V1Secret:
    """The Secret the Job ``name`` reads ``token`` through (``GITCONFIG`` and the credentials it answers with), owned
    by the Job, which is created first so that it has its ``uid``: the Secret goes when the Job does. No
    ``blockOwnerDeletion``, which would need more than the API's Role allows. The Job's pod waits for it to mount."""
    from kubernetes import client as k8s

    return k8s.V1Secret(
        metadata=k8s.V1ObjectMeta(
            name=f"{name}-git",
            labels={"app": LABEL, "compose-api-build": name},
            owner_references=[k8s.V1OwnerReference(api_version="batch/v1", kind="Job", name=name, uid=uid)],
        ),
        type="Opaque",
        string_data={"gitconfig": GITCONFIG, "credentials": f"username=x-access-token\npassword={token}\n"},
    )


def _credentials(job_name: str) -> tuple[V1Volume, list[V1EnvVar], list[V1VolumeMount]]:
    """The Secret's volume, and what a container that reads it adds: the variable naming its gitconfig, the mount."""
    from kubernetes import client as k8s

    volume = k8s.V1Volume(name=CREDENTIALS_VOLUME, secret=k8s.V1SecretVolumeSource(secret_name=f"{job_name}-git"))
    env = [k8s.V1EnvVar(name="GIT_CONFIG_GLOBAL", value=f"{CREDENTIALS_DIR}/gitconfig")]
    mounts = [k8s.V1VolumeMount(name=CREDENTIALS_VOLUME, mount_path=CREDENTIALS_DIR, read_only=True)]
    return volume, env, mounts


def _scratch_job(
    name: str,
    site: BuildSite,
    image: str,
    script: str,
    env: dict[str, str],
    deadline_seconds: int,
    credentials: bool = False,
) -> V1Job:
    """A Job of one unprivileged container: the service user, no service account token, nothing mounted but an
    emptyDir at ``SCRATCH_DIR`` (and, with ``credentials``, its Secret: ``credentials_secret``); what it produces it
    prints, between ``INSPECT_MARKER`` lines (``read_inspection_log``), since its log is all it leaves."""
    from kubernetes import client as k8s

    variables = [k8s.V1EnvVar(name=k, value=v) for k, v in env.items()]
    mounts = [k8s.V1VolumeMount(name="scratch", mount_path=SCRATCH_DIR)]
    volumes = [k8s.V1Volume(name="scratch", empty_dir=k8s.V1EmptyDirVolumeSource())]
    if credentials:
        volume, more_env, more_mounts = _credentials(name)
        variables, mounts, volumes = variables + more_env, mounts + more_mounts, [*volumes, volume]
    labels = {"app": LABEL, "compose-api-build": name}
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(name=name, labels=labels),
        spec=k8s.V1JobSpec(
            backoff_limit=0,
            ttl_seconds_after_finished=3600,
            active_deadline_seconds=deadline_seconds,
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(labels=labels),
                spec=k8s.V1PodSpec(
                    restart_policy="Never",
                    node_selector={"vlan": "internal"},
                    automount_service_account_token=False,
                    containers=[
                        k8s.V1Container(
                            name=INSPECT_CONTAINER,
                            image=image,
                            command=["/bin/bash", "-c", script],
                            env=variables,
                            security_context=k8s.V1SecurityContext(
                                privileged=False,
                                run_as_user=site.run_as_uid or None,
                                run_as_group=site.run_as_gid or None,
                                run_as_non_root=bool(site.run_as_uid),
                                allow_privilege_escalation=False,
                            ),
                            volume_mounts=mounts,
                        )
                    ],
                    volumes=volumes,
                ),
            ),
        ),
    )


PIXI_TOML_ENV = "PIXI_TOML_B64"
LOCKED = "pixi.lock"
LOCK_ERROR = "lock.err"
GIT_SPEC = "git"  # from conda-forge, for the git sources a lock resolves (viva-pde-particle's, first: 7c-5)
GIT_LFS_SPEC = (
    "git-lfs"  # from conda-forge, for a private source's Git LFS files (v2ecoli's ParCa state, since v2ecoli #1023)
)


EVIDENCE_ERROR = "evidence.err"


@dataclass(frozen=True)
class Evidence:
    """The tests an entry names as evidence for its accepted findings (``RegistryEntry.accepted_findings``), each a
    path in its repository at the commit it is pinned to."""

    url: str
    commit: str
    paths: tuple[str, ...]


def evidence_script(evidence: Sequence[Evidence]) -> str:
    """Before locking: each entry's evidence paths looked up at its pinned commit, fetched alone (``--depth 1``) with
    the Job's git, so a private repository's through the Job's credential helper and a public one's anonymously. A
    path must be a file there (mode 100644 or 100755): not a folder, a link or nothing. Each that is not, or a
    repository that cannot be fetched, is a line of ``EVIDENCE_ERROR``."""
    git = f"pixi exec --spec {GIT_SPEC} -- git"
    lines = []
    for i, item in enumerate(evidence):
        repo, where = f"evidence/{i}", f"{item.url} at {item.commit}"
        lines += [
            f"{git} init -q {repo}",
            f"if {git} -C {repo} fetch -q --depth 1 -- {shlex.quote(item.url)} {shlex.quote(item.commit)}; then",
            *(
                f"  case \"$({git} -C {repo} ls-tree --format='%(objectmode) %(objecttype)'"
                f" {shlex.quote(item.commit)} -- {shlex.quote(path)})\" in '100644 blob'|'100755 blob') ;;"
                f" *) echo {shlex.quote(f'{path} is not a file in {where}')} >> {EVIDENCE_ERROR} ;; esac"
                for path in item.paths
            ),
            f"else echo {shlex.quote(f'{where} could not be fetched')} >> {EVIDENCE_ERROR}; fi",
        ]
    return "".join(f"{line}\n" for line in lines)


def lock_script(evidence: Sequence[Evidence] = ()) -> str:
    """Inside the pixi image, unprivileged, in scratch: lock the workspace the Job carries (base64, in the env) and
    print the lock, or why it did not resolve, or (``evidence``) which accepted finding's evidence is missing, before
    locking anything. Locking reads packages' metadata, which can run their build code: it happens here, never in the
    API pod. pixi resolves a git source with the git executable, which the pixi image lacks and an unprivileged Job
    cannot apt-get, so `pixi exec` fetches it from conda-forge (`GIT_SPEC`)."""
    head = dedent(f"""\
        set -u
        cd {SCRATCH_DIR}
        export HOME={SCRATCH_DIR} PIXI_CACHE_DIR={SCRATCH_DIR}/cache RATTLER_CACHE_DIR={SCRATCH_DIR}/cache \\
          UV_CACHE_DIR={SCRATCH_DIR}/uv
        echo "${PIXI_TOML_ENV}" | base64 -d > pixi.toml
        """)
    tail = dedent(f"""\
        if [ -s {EVIDENCE_ERROR} ]; then kind={EVIDENCE_ERROR}
        elif pixi exec --spec {GIT_SPEC} -- pixi lock > lock.out 2> {LOCK_ERROR}; then kind={LOCKED}
        else kind={LOCK_ERROR}; fi
        echo "{INSPECT_MARKER} $kind"
        cat "$kind"
        echo
        echo "{INSPECT_MARKER} end"
        """)
    return head + evidence_script(evidence) + tail


def lock_job(
    name: str,
    site: BuildSite,
    pixi_image: str,
    toml: str,
    credentials: bool = False,
    evidence: Sequence[Evidence] = (),
) -> V1Job:
    """The Job that locks a composed environment's ``pixi.toml`` (docs/plan-environment-composition.md, step 3),
    checking first that its entries' ``evidence`` is where they say; with ``credentials``, one that reads private
    repositories (their evidence included) through its Secret."""
    env = {PIXI_TOML_ENV: base64.b64encode(toml.encode()).decode()}
    script = lock_script(evidence)
    return _scratch_job(name, site, pixi_image, script, env, deadline_seconds=1800, credentials=credentials)


PYPROJECT_ENV = "PYPROJECT_B64"
UV_LOCKED = "uv.lock"
UV_ERROR = "uv.err"


def uv_lock_script() -> str:
    """Inside the pixi image, unprivileged, in scratch: lock the uv project the Job carries with uv (fetched from
    conda-forge by `pixi exec`, with git for git sources), and print the lock or why it did not resolve."""
    return dedent(f"""\
        set -u
        cd {SCRATCH_DIR}
        export HOME={SCRATCH_DIR} PIXI_CACHE_DIR={SCRATCH_DIR}/cache RATTLER_CACHE_DIR={SCRATCH_DIR}/cache \\
          UV_CACHE_DIR={SCRATCH_DIR}/uv
        echo "${PYPROJECT_ENV}" | base64 -d > pyproject.toml
        if pixi exec --spec uv --spec {GIT_SPEC} -- uv lock > uv.out 2> {UV_ERROR}; then kind={UV_LOCKED}
        else kind={UV_ERROR}; fi
        echo "{INSPECT_MARKER} $kind"
        cat "$kind"
        echo
        echo "{INSPECT_MARKER} end"
        """)


def uv_lock_job(name: str, site: BuildSite, pixi_image: str, project: str, credentials: bool = False) -> V1Job:
    """The Job that locks a composed version's uv project (docs/plan-environment-composition.md, step 4b)."""
    env = {PYPROJECT_ENV: base64.b64encode(project.encode()).decode()}
    return _scratch_job(name, site, pixi_image, uv_lock_script(), env, deadline_seconds=1800, credentials=credentials)


async def _create(builds: K8sBuilds, name: str, job: V1Job, token: str | None) -> None:
    """Create the Job ``name`` and then, when it reads private repositories, its Secret (``credentials_secret``). A
    Secret that cannot be created takes the Job with it, rather than leave its pod waiting for it until the Job's
    deadline."""
    created = await asyncio.to_thread(builds.create, job)
    if token is None:
        return
    try:
        await asyncio.to_thread(builds.create_secret, credentials_secret(name, _uid(name, created), token))
    except BaseException:  # cancelled as well
        try:
            await asyncio.to_thread(builds.delete, name)
        except Exception:  # the Secret's failure is the one to report
            logger.exception(f"The Job {name} could not be deleted after its Secret was not made")
        raise


def _uid(name: str, created: V1Job) -> str:
    uid = created.metadata.uid if created.metadata is not None else None
    if not uid:
        raise RuntimeError(f"the Job {name} was created without a uid to own its Secret")
    return str(uid)


async def _run_scratch_job(name: str, job: V1Job, poll_seconds: float, token: str | None = None) -> dict[str, str]:
    """Create ``job`` (with its Secret, given ``token``) and wait for it: the files it printed, by kind ({} when it
    printed none to its end)."""
    builds = k8s_builds()
    await _create(builds, name, job, token)
    deadline = asyncio.get_running_loop().time() + 1860
    state = "running"
    while state == "running" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(poll_seconds)
        state, why = await asyncio.to_thread(builds.state, name)
        if state == "failed":
            logger.warning(f"Job {name} failed: {why}")
    return read_inspection_log(await asyncio.to_thread(builds.container_log, name, INSPECT_CONTAINER))


async def uv_lock(
    project: str, pixi_image: str, suffix: str, sources: Sequence[PrivateSource] = (), poll_seconds: float = 5.0
) -> str:
    """Lock ``project`` with uv in a Job of its own (reading the private repositories ``sources``): the ``uv.lock``
    text. `LockFailedError` with uv's explanation when it does not resolve; `RuntimeError` when the Job failed without
    saying."""
    site = BuildSite.from_settings(get_settings())
    name = f"uvlock-{hashlib.sha256(project.encode()).hexdigest()[:12]}-{suffix.lower()[:5]}"
    token = await token_for(sources) if sources else None
    job = uv_lock_job(name, site, pixi_image, project, credentials=token is not None)
    found = await _run_scratch_job(name, job, poll_seconds, token)
    if UV_LOCKED in found:
        return found[UV_LOCKED]
    if UV_ERROR in found:
        raise LockFailedError(found[UV_ERROR].strip()[-4000:])
    raise RuntimeError(f"uv lock Job {name} ended without a lock or an explanation")


class LockFailedError(Exception):
    """The workspace did not resolve; the message is pixi's explanation (the conflicting requirements)."""


class EvidenceMissingError(Exception):
    """An accepted finding's evidence is not in its entry's repository at the pinned commit; the message says which."""


async def lock_composed(
    toml: str,
    pixi_image: str,
    suffix: str,
    sources: Sequence[PrivateSource] = (),
    poll_seconds: float = 5.0,
    evidence: Sequence[Evidence] = (),
) -> str:
    """Lock ``toml`` in a Job of its own (reading the private repositories ``sources``) and wait for it: the
    ``pixi.lock`` text. `EvidenceMissingError` when an entry's ``evidence`` is not at its commit; `LockFailedError`
    when it does not resolve, with pixi's explanation; `RuntimeError` when the Job failed without saying."""
    site = BuildSite.from_settings(get_settings())
    name = f"lock-{hashlib.sha256(toml.encode()).hexdigest()[:12]}-{suffix.lower()[:5]}"
    token = await token_for(sources) if sources else None
    job = lock_job(name, site, pixi_image, toml, credentials=token is not None, evidence=evidence)
    found = await _run_scratch_job(name, job, poll_seconds, token)
    if LOCKED in found:
        return found[LOCKED]
    if EVIDENCE_ERROR in found:
        raise EvidenceMissingError(found[EVIDENCE_ERROR].strip()[-4000:])
    if LOCK_ERROR in found:
        raise LockFailedError(found[LOCK_ERROR].strip()[-4000:])
    raise RuntimeError(f"lock Job {name} ended without a lock or an explanation")


async def inspect_prebuilt(
    image: str, inspection: Inspection, suffix: str, poll_seconds: float = 5.0
) -> dict[str, str]:
    """Run ``image``'s inspection Job and wait for it: the files it printed, by kind ({} when it failed)."""
    site = BuildSite.from_settings(get_settings())
    digest = image.rpartition("@sha256:")[2][:12] or "image"
    name = f"inspect-{digest}-{suffix.lower()[:5]}"
    builds = k8s_builds()
    await asyncio.to_thread(builds.create, inspection_job(name, site, image, inspection))
    deadline = asyncio.get_running_loop().time() + 960
    state = "running"
    while state == "running" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(poll_seconds)
        state, why = await asyncio.to_thread(builds.state, name)
        if state == "failed":
            logger.warning(f"Inspection Job {name} failed: {why}")
    log = await asyncio.to_thread(builds.container_log, name, INSPECT_CONTAINER)
    return read_inspection_log(log)


ACCOUNTS_FILE = "/etc/passwd"
#: the compose-api image's own interpreter: the system `python` on its PATH has none of the image's packages
ARTIFACT_PYTHON = "/app/.venv/bin/python"
ARTIFACT_MODULE = "compose_api.environments.artifact_extract"
#: the label an artifact Job's pod carries. The production NetworkPolicy (kustomize/overlays/compose-api-rke) selects by
#: it and allows nothing: the pod has no network, which its first step (`fence`) checks before the archive is opened
ARTIFACT_NETWORK_LABEL = "compose-api-network"
ARTIFACT_NETWORK_NONE = "none"
#: the memory a conversion step may take (limit) and asks a node for (request), and the CPU it asks for. No CPU limit:
#: one only slows a step, and a step that asks for none is starved by a busy node. The limits bound what an untrusted
#: archive can make a step take of its node: the extract holds one zip entry's headers and a one-megabyte buffer, but
#: reads the zip's whole central directory, so a zip of millions of entries is stopped there (the Job fails); the
#: convert builds the image of a tree no larger than the cap allows, and its limit is `CONVERT_MEMORY_FACTOR` times the
#: cap. The fence only waits on a socket; the stage and the copy move a file.
ARTIFACT_STEP_RESOURCES = {
    "fence": {"memory_request": "32Mi", "memory_limit": "128Mi", "cpu": "50m"},
    "stage": {"memory_request": "32Mi", "memory_limit": "2Gi", "cpu": "100m"},
    "extract": {"memory_request": "128Mi", "memory_limit": "2Gi", "cpu": "250m"},
    "convert": {"memory_request": "1Gi", "cpu": "1"},
    "copy": {"memory_request": "32Mi", "memory_limit": "2Gi", "cpu": "100m"},
}
CONVERT_MEMORY_FACTOR = 3


def conversion_name(simulator_version: SimulatorVersion, suffix: str) -> str:
    """The name of the artifact Job that makes ``simulator_version``'s image, which also names its staging folder."""
    return f"convert-{simulator_version.container_def_hash[:12]}-{suffix.lower()[:5]}"


def artifact_job(
    name: str,
    site: BuildSite,
    *,
    staging: Path,
    sha256: str,
    image_bytes: int,
    max_bytes: int,
    final: Path,
    artifact_image: str,
    accounts_configmap: str,
) -> V1Job:
    """A Job that makes a private build's SIF from the run's artifact, which the API has already downloaded as a zip to
    ``staging`` on the shared store. It holds no token and its pod has no network (``ARTIFACT_NETWORK_LABEL``: a
    NetworkPolicy selects it). Five steps in order. Only ``stage`` and ``copy`` mount the shared store, and neither
    reads what is in a file it moves:

    1. ``fence`` (init): compose-api's own image. Tries a TCP connection to the cluster's API server and to a public
       address and fails the Job if either is accepted: a cluster that does not enforce the policy never gets as far as
       the untrusted archive.
    2. ``stage`` (init): the shared store read-only; copies the staged zip, a regular file, to scratch, unopened.
    3. ``extract`` (init): compose-api's own image, offline, scratch alone: writes the zip's ``image.tar`` to scratch if
       it is exactly the size and sha256 the build's trusted publish job measured of it.
    4. ``convert`` (init): apptainer, unprivileged and as the service user, removes the zip and builds the SIF from the
       archive in scratch. No shared mount, no token.
    5. ``copy`` (container): the only step writing the shared store; it copies the SIF to ``final`` through a partial
       file and a rename.

    The zip is copied, not mounted: a ``subPath`` of its folder would be resolved by the kubelet as root, which a shared
    filesystem that squashes root refuses unless every folder above it is open to others, and the staging folder is
    owner-only.

    Scratch is an emptyDir with a size limit of ``SCRATCH_CAP_FACTOR`` times ``max_bytes``, enforced by eviction, and it
    holds apptainer's temporary and cache files too. Nothing runs as root or without a uid (a site with no service uid
    is refused, fail closed, because apptainer then runs as the image's default user), with every capability dropped,
    the runtime's default seccomp profile and a read-only root filesystem."""
    from kubernetes import client as k8s

    if site.run_as_uid <= 0 or site.run_as_gid <= 0:
        raise ValueError("an artifact Job needs a non-root service uid and gid: refusing to run as the image's default")
    mount = Path(site.pvc_mount_path)
    if not Path(staging).is_relative_to(mount) or Path(staging) == mount or ".." in Path(staging).parts:
        raise ValueError(f"the staging folder {staging} is not a folder on the shared store ({site.pvc_mount_path})")
    labels = {"app": LABEL, "compose-api-build": name}
    security = k8s.V1SecurityContext(
        privileged=False,
        run_as_user=site.run_as_uid,
        run_as_group=site.run_as_gid,
        run_as_non_root=True,
        allow_privilege_escalation=False,
        read_only_root_filesystem=True,
        capabilities=k8s.V1Capabilities(drop=["ALL"]),
    )
    scratch = k8s.V1VolumeMount(name="scratch", mount_path=SCRATCH_DIR)
    passwd = k8s.V1VolumeMount(name="passwd", mount_path=ACCOUNTS_FILE, sub_path="passwd", read_only=True)
    shared = k8s.V1VolumeMount(name="shared", mount_path=site.pvc_mount_path, sub_path=site.pvc_sub_path or None)
    shared_read_only = k8s.V1VolumeMount(
        name="shared", mount_path=site.pvc_mount_path, sub_path=site.pvc_sub_path or None, read_only=True
    )
    sif = f"{SCRATCH_DIR}/image.sif"
    tar = f"{SCRATCH_DIR}/image.tar"
    zipped = f"{SCRATCH_DIR}/{STAGED_ZIP}"
    source = shlex.quote(str(Path(staging) / STAGED_ZIP))

    def resources(step: str) -> V1ResourceRequirements:
        """A step's requests and limits: its memory and CPU (``ARTIFACT_STEP_RESOURCES``), and the ephemeral storage of
        the site, if it sets one (the scratch volume's limit bounds the node's disk; the request places the pod on a
        node with room)."""
        from kubernetes.utils.quantity import parse_quantity

        wanted = ARTIFACT_STEP_RESOURCES[step]
        limit = wanted.get("memory_limit", str(CONVERT_MEMORY_FACTOR * max_bytes))
        request = wanted["memory_request"]
        if parse_quantity(request) > parse_quantity(limit):  # type: ignore[no-untyped-call]
            request = limit  # a cap so small that its multiple is below the request: the cluster refuses such a pod
        requests = {"memory": request, "cpu": wanted["cpu"]}
        limits = {"memory": limit}
        if site.ephemeral_storage:
            requests["ephemeral-storage"] = limits["ephemeral-storage"] = site.ephemeral_storage
        return k8s.V1ResourceRequirements(requests=requests, limits=limits)

    step = [ARTIFACT_PYTHON, "-m", ARTIFACT_MODULE]
    fence = k8s.V1Container(
        name="fence",
        image=artifact_image,
        command=[*step, "fence"],
        security_context=security,
        resources=resources("fence"),
    )
    stage = k8s.V1Container(
        name="stage",
        image=site.image,
        command=[
            "/bin/bash",
            "-c",
            "set -eu\n"
            f"if [ ! -f {source} ] || [ -L {source} ]; then\n"
            f"  echo '{LINE_PREFIX}the staged download is missing or is not a regular file' >&2; exit 1\n"
            "fi\n"
            f"cp {source} {zipped} || {{ echo '{LINE_PREFIX}the staged download could not be copied' >&2; exit 1; }}\n",
        ],
        security_context=security,
        resources=resources("stage"),
        volume_mounts=[scratch, shared_read_only],
    )
    extract = k8s.V1Container(
        name="extract",
        image=artifact_image,
        command=[*step, "extract"],
        env=[
            k8s.V1EnvVar(name="ZIP", value=zipped),
            k8s.V1EnvVar(name="DEST", value=tar),
            k8s.V1EnvVar(name="SHA256", value=sha256),
            k8s.V1EnvVar(name="IMAGE_BYTES", value=str(image_bytes)),
            k8s.V1EnvVar(name="MAX_BYTES", value=str(max_bytes)),
        ],
        security_context=security,
        resources=resources("extract"),
        volume_mounts=[scratch],
    )
    convert = k8s.V1Container(
        name="convert",
        image=site.image,
        # apptainer unpacks the image's root filesystem into APPTAINER_TMPDIR: it must be scratch, never the node's /tmp
        command=[
            "/bin/bash",
            "-c",
            f"set -eu\nrm -f {zipped}\nmkdir -p {SCRATCH_DIR}/apptainer-tmp {SCRATCH_DIR}/cache\n"
            f"apptainer build {sif} docker-archive:{tar}\n",
        ],
        env=[
            k8s.V1EnvVar(name="APPTAINER_CACHEDIR", value=f"{SCRATCH_DIR}/cache"),
            k8s.V1EnvVar(name="APPTAINER_TMPDIR", value=f"{SCRATCH_DIR}/apptainer-tmp"),
        ],
        security_context=security,
        resources=resources("convert"),
        volume_mounts=[scratch, passwd],
    )
    # a partial file per pod: a restarted conversion must not share one with the Job it replaces. The image must be a
    # regular file: a symlink would copy whatever it points at.
    partial = shlex.quote(f"{final}.part-") + '"$HOSTNAME"'
    copy = k8s.V1Container(
        name="copy",
        image=site.image,
        command=[
            "/bin/bash",
            "-c",
            "set -eu\n"
            f"if [ ! -f {sif} ] || [ -L {sif} ]; then\n"
            f"  echo '{LINE_PREFIX}no regular image.sif was made' >&2; exit 1\n"
            "fi\n"
            f"cp {sif} {partial}\nmv {partial} {shlex.quote(str(final))}\n",
        ],
        security_context=security,
        resources=resources("copy"),
        volume_mounts=[scratch, shared],
    )
    volumes = [
        k8s.V1Volume(
            name="scratch",
            empty_dir=k8s.V1EmptyDirVolumeSource(size_limit=str(SCRATCH_CAP_FACTOR * max_bytes)),
        ),
        k8s.V1Volume(
            name="passwd",
            config_map=k8s.V1ConfigMapVolumeSource(
                name=accounts_configmap,
                items=[k8s.V1KeyToPath(key="passwd", path="passwd")],
            ),
        ),
        k8s.V1Volume(
            name="shared",
            persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name=site.pvc_claim),
        ),
    ]
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(name=name, labels=labels),
        spec=k8s.V1JobSpec(
            backoff_limit=0,
            ttl_seconds_after_finished=3600,
            active_deadline_seconds=site.timeout_seconds,
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(labels={**labels, ARTIFACT_NETWORK_LABEL: ARTIFACT_NETWORK_NONE}),
                spec=k8s.V1PodSpec(
                    restart_policy="Never",
                    node_selector={"vlan": "internal"},
                    automount_service_account_token=False,
                    enable_service_links=False,  # no other service's address in the environment
                    security_context=k8s.V1PodSecurityContext(
                        fs_group=site.run_as_gid,
                        supplemental_groups=list(site.supplemental_groups) or None,
                        seccomp_profile=k8s.V1SeccompProfile(type="RuntimeDefault"),
                    ),
                    init_containers=[fence, stage, extract, convert],
                    containers=[copy],
                    volumes=volumes,
                ),
            ),
        ),
    )


FILES_ENV = "COMPOSE_FILES_GZ_B64_"  # + the chunk's index
_CHUNK = 96 * 1024  # each environment string stays under Linux's 128 KiB


def encode_files(files: dict[str, str]) -> list[str]:
    """The files beside a definition (``pixi.composed_files``) as the build Job carries them: a gzipped tar (no
    timestamps, so the same each time), base64, in chunks of at most 96 KiB, one per environment string."""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as zipped, tarfile.open(fileobj=zipped, mode="w") as tar:
        for name, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o644
            tar.addfile(info, io.BytesIO(data))
    encoded = base64.b64encode(buffer.getvalue()).decode()
    return [encoded[i : i + _CHUNK] for i in range(0, len(encoded), _CHUNK)] or [""]


def unpack_files_script(chunks: int, directory: str) -> str:
    """The build script's lines that rebuild the files from their chunks, into ``directory``."""
    joined = " ".join(f'"${FILES_ENV}{i}"' for i in range(chunks))
    return f"mkdir -p {directory}\nprintf '%s' {joined} | base64 -d | tar -xz -C {directory}\n"


def build_script(before: str = "", options: str = "") -> str:
    """PRIVILEGED, as root, in scratch: the image built from the definition the Job carries (base64, in the env),
    after the lines ``before`` and with the build options ``options``. Apptainer's temporary sandbox and its cache go
    in the scratch volume too, not the container's own /tmp and /root, so everything the build writes is the volume
    the Job requests ephemeral storage for."""
    return (
        dedent(f"""\
        set -eu
        export APPTAINER_TMPDIR={WORK_DIR}/scratch APPTAINER_CACHEDIR={WORK_DIR}/cache
        mkdir -p "$APPTAINER_TMPDIR" "$APPTAINER_CACHEDIR"
        apptainer --version
        echo "${DEFINITION_ENV}" | base64 -d | gunzip > {WORK_DIR}/image.def
        """)
        + before
        + f"apptainer build {options}{WORK_DIR}/image.sif {WORK_DIR}/image.def\nls -la {WORK_DIR}/image.sif\n"
    )


# --- a private repository's build (docs/plan-private-repo-usage.md, C) -----------------------------------------------
#
# The token never reaches the privileged build container: an unprivileged container before it clones each private
# repository at its locked commit into the work volume, and the build fetches from those clones, bound at
# ``BUILD_GIT_MOUNT``, through a gitconfig of file URLs (APPTAINERENV_ carries it into %post, and neither the bind nor
# the variable is kept in the image: measured with Apptainer 1.3.6 in P0). So the definition, and its hash, is that of
# any version, and a build longer than the token's hour still finishes.

GIT_DIR = f"{WORK_DIR}/git"
# The clone runs when the build's pod starts, which can wait for a node with room for its scratch: its token is one
# with nearly all of its hour left. A pod that waits longer fails to clone, and its build with it.
BUILD_TOKEN_LIFETIME_SECONDS = 55 * 60
BUILD_GIT_MOUNT = "/mnt"  # a bind needs a destination the base image has; the pixi image has /mnt
# The private sources' Git LFS objects, in one store beside their clones (objects are named by their content's hash,
# so the sources share it). The install's git reads them through `lfs.storage` (`gitconfig_for`): it checks a source
# out from a copy of the clone that has no LFS objects of its own (uv's cache), and Git LFS reaches a file URL only
# through a literal `file://` remote, never through `insteadOf`, so no remote can serve them.
LFS_STORE = "lfs"
CLONE_CONTAINER = "clone"
_LOCKED_GIT_URL = re.compile(r"git\+(https://[^\s?#]+)")


@dataclass(frozen=True)
class PrivateBuild:
    """What a private repository's build needs besides the definition: the repositories at their commits, the pixi
    image (whose git, from conda-forge, clones them), and the lock (every git URL the build fetches)."""

    sources: tuple[PrivateSource, ...]
    pixi_image: str
    lock: str


def build_gitconfig(private: PrivateBuild) -> str:
    """The build's gitconfig (`gitconfig_for`), for every git URL its lock fetches."""
    return gitconfig_for(private.sources, _LOCKED_GIT_URL.findall(private.lock))


def gitconfig_for(sources: Sequence[PrivateSource], urls: Iterable[str]) -> str:
    """A gitconfig that fetches each of ``sources``, spelled with or without `.git`, from its clone by a file URL,
    the clone of the i-th at `BUILD_GIT_MOUNT`/i. git rewrites a URL by the longest prefix it matches, so any other of
    ``urls`` (those fetched) that one of those is a prefix of maps to itself. The clones' owner may not be git's user,
    so all are trusted; and a source's commit may be fetched by id. A URL fetched but not among ``urls`` that one of
    the sources' is a prefix of (a dependency's, not known before its lock) is sent to a clone that is not there, so
    its fetch fails: it never reaches another repository."""
    lines = []
    spellings: set[str] = set()
    for index, source in enumerate(sources):
        bare = source.url.removesuffix(".git")
        lines += [f'[url "file://{BUILD_GIT_MOUNT}/{index}"]', f"\tinsteadOf = {bare}", f"\tinsteadOf = {bare}.git"]
        spellings |= {bare, f"{bare}.git"}
    for url in sorted(set(urls) - spellings):
        if any(url.startswith(spelling) for spelling in spellings):
            lines += [f'[url "{url}"]', f"\tinsteadOf = {url}"]
    lines += ["[safe]", "\tdirectory = *", "[uploadpack]", "\tallowAnySHA1InWant = true"]
    lines += ["[lfs]", f"\tstorage = {BUILD_GIT_MOUNT}/{LFS_STORE}"]
    return "\n".join(lines) + "\n"


def clone_script(private: PrivateBuild, work: str = WORK_DIR) -> str:
    """UNPRIVILEGED, before the build, with the token: each private repository's locked commit fetched into the work
    volume ``work`` (git and Git LFS from conda-forge, as in a lock Job), with its Git LFS files in the shared store
    (`LFS_STORE`), then the gitconfig the build reads them through."""
    git, git_dir, home = f"pixi exec --spec {GIT_SPEC} --spec {GIT_LFS_SPEC} -- git", f"{work}/git", f"{work}/clone"
    store = shlex.quote(f"{git_dir}/{LFS_STORE}")
    fetches = "".join(
        f"{git} init -q {git_dir}/{i}\n"
        f"{git} -C {git_dir}/{i} fetch -q --depth 1 {shlex.quote(s.url)} {shlex.quote(s.commit)}\n"
        # the commit's Git LFS files (none for a source without LFS rules), then into the shared store: lfs.storage
        # would also send the fetch to look for them there at the source
        f"{git} -C {git_dir}/{i} lfs fetch {shlex.quote(s.url)} {shlex.quote(s.commit)}\n"
        f"if [ -d {git_dir}/{i}/.git/lfs/objects ]; then mkdir -p {store}/objects && "
        f"cp -R {git_dir}/{i}/.git/lfs/objects/. {store}/objects/; fi\n"
        for i, s in enumerate(private.sources)
    )
    return (
        f"set -eu\nexport HOME={home} PIXI_CACHE_DIR={home}/cache RATTLER_CACHE_DIR={home}/cache\n"
        f"{fetches}"
        f"cat > {git_dir}/gitconfig <<'COMPOSE_API_GITCONFIG'\n{build_gitconfig(private)}COMPOSE_API_GITCONFIG\n"
        f"rm -rf {home}\n"
    )


def _clone_container(name: str, site: BuildSite, private: PrivateBuild, work: V1VolumeMount) -> V1Container:
    from kubernetes import client as k8s

    _volume, env, mounts = _credentials(name)
    return k8s.V1Container(
        name=CLONE_CONTAINER,
        image=private.pixi_image,
        command=["/bin/bash", "-c", clone_script(private)],
        env=env,
        security_context=k8s.V1SecurityContext(
            privileged=False,
            run_as_user=site.run_as_uid or None,
            run_as_group=site.run_as_gid or None,
            run_as_non_root=bool(site.run_as_uid),
            allow_privilege_escalation=False,
        ),
        volume_mounts=[work, *mounts],
    )


def _publish_inspections(inspections: dict[str, Path]) -> str:
    """Each file read from the image (file kind -> its target) written beside its target and renamed, if it was."""
    return "".join(
        f'if [ -f {WORK_DIR}/image.{kind} ]; then cp {WORK_DIR}/image.{kind} "{target}.part-$HOSTNAME" && '
        f'mv -f "{target}.part-$HOSTNAME" "{target}"; fi\n'
        for kind, target in inspections.items()
    )


def publish_script(container: Path, inspections: dict[str, Path] | None = None) -> str:
    """As the service user: the image written beside its target and renamed, so a reader never sees a partial one;
    then whatever the build read from it (``inspections``: file kind -> its target), each only if it was written."""
    extra = _publish_inspections(inspections or {})
    return (
        dedent(f"""\
        set -eu
        id
        mkdir -p "{container.parent}"
        cp {WORK_DIR}/image.sif "{container}.part-$HOSTNAME"
        mv -f "{container}.part-$HOSTNAME" "{container}"
        ls -la "{container}"
        """)
        + extra
        + 'echo "Finished building container."\n'
    )


def encode_definition(definition: str) -> str:
    """How the build Job carries a definition (``DEFINITION_ENV``): gzipped (no timestamp, so the same each time),
    then base64."""
    return base64.b64encode(gzip.compress(definition.encode(), compresslevel=9, mtime=0)).decode()


def build_job(
    name: str,
    site: BuildSite,
    definition: str,
    container: Path,
    inspection: Inspection | None = None,
    files: dict[str, str] | None = None,
    private: PrivateBuild | None = None,
) -> V1Job:
    """The build Job, as a value (what a test reads). With ``inspection``, the image is read back once built, and
    what was read is placed beside it (``get_image_inspection_file``). With ``private``, its private repositories are
    cloned first, by a container that reads them through the Job's Secret (``credentials_secret``)."""
    from kubernetes import client as k8s

    env = [k8s.V1EnvVar(name=DEFINITION_ENV, value=encode_definition(definition))]
    before, options = "", ""
    if files:  # a composed definition's files, written where it copies them from (pixi.BUILD_FILES)
        from compose_api.environments.pixi import BUILD_FILES

        chunks = encode_files(files)
        env += [k8s.V1EnvVar(name=f"{FILES_ENV}{i}", value=chunk) for i, chunk in enumerate(chunks)]
        before = unpack_files_script(len(chunks), BUILD_FILES)
    if private is not None:
        before += f"export APPTAINERENV_GIT_CONFIG_GLOBAL={BUILD_GIT_MOUNT}/gitconfig\n"
        options = f"--bind {GIT_DIR}:{BUILD_GIT_MOUNT} "
    script = build_script(before, options)
    inspections: dict[str, Path] = {}
    if inspection is not None:
        script += inspect_script(inspection)
        if inspection.describe_script is not None:
            encoded = base64.b64encode(inspection.describe_script.encode()).decode()
            env.append(k8s.V1EnvVar(name=DESCRIBE_ENV, value=encoded))
        stem = container.name.removesuffix(".sif")
        inspections = {kind: get_image_inspection_file(stem, kind) for kind in INSPECTIONS}

    shared = k8s.V1VolumeMount(name="shared", mount_path=site.pvc_mount_path, sub_path=site.pvc_sub_path or None)
    work = k8s.V1VolumeMount(name="work", mount_path=WORK_DIR)
    # A request, not a limit: the scheduler places the build on a node with that much disk free (k8s-wn-02 filled up
    # mid-build on 2026-10-24, "[Errno 28] No space left on device"), and a build that needs more is not evicted.
    scratch = (
        k8s.V1ResourceRequirements(requests={"ephemeral-storage": site.ephemeral_storage})
        if site.ephemeral_storage
        else None
    )
    volumes = [
        k8s.V1Volume(
            name="shared",
            persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name=site.pvc_claim),
        ),
        k8s.V1Volume(name="work", empty_dir=k8s.V1EmptyDirVolumeSource()),
    ]
    clone = []
    if private is not None:
        clone = [_clone_container(name, site, private, work)]
        volumes.append(_credentials(name)[0])
    labels = {"app": LABEL, "compose-api-build": name}
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(name=name, labels=labels),
        spec=k8s.V1JobSpec(
            backoff_limit=0,  # a failed build is reported, not retried behind the caller's back
            ttl_seconds_after_finished=86400,
            active_deadline_seconds=site.timeout_seconds,
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(labels=labels),
                spec=k8s.V1PodSpec(
                    restart_policy="Never",
                    node_selector={"vlan": "internal"},
                    security_context=k8s.V1PodSecurityContext(
                        fs_group=site.run_as_gid or None, supplemental_groups=list(site.supplemental_groups) or None
                    ),
                    init_containers=[
                        *clone,
                        k8s.V1Container(
                            name="build",
                            image=site.image,
                            command=["/bin/bash", "-c", script],
                            env=env,
                            security_context=k8s.V1SecurityContext(privileged=True, run_as_user=0),
                            resources=scratch,
                            volume_mounts=[work],
                        ),
                    ],
                    containers=[
                        k8s.V1Container(
                            name="copy",
                            image=site.image,
                            command=["/bin/bash", "-c", publish_script(container, inspections)],
                            security_context=k8s.V1SecurityContext(
                                privileged=False,
                                run_as_user=site.run_as_uid,
                                run_as_group=site.run_as_gid,
                                run_as_non_root=bool(site.run_as_uid),
                                allow_privilege_escalation=False,
                            ),
                            volume_mounts=[shared, work],
                        )
                    ],
                    volumes=volumes,
                ),
            ),
        ),
    )


def _reread_setup() -> str:
    """As in ``build_script``: Apptainer's temporary files in the work volume, not the container's /tmp and /root."""
    return dedent(f"""\
        set -u
        export APPTAINER_TMPDIR={WORK_DIR}/scratch APPTAINER_CACHEDIR={WORK_DIR}/cache
        mkdir -p "$APPTAINER_TMPDIR" "$APPTAINER_CACHEDIR"
        """)


def reread_job(name: str, site: BuildSite, container: Path, inspection: Inspection) -> V1Job:
    """A Job that reads back a shared image already built, as its build would have (``inspect_script``): for a version
    whose image was built before builds read images back. As in a build, the privileged container sees only the work
    volume: the service user copies the image in from the shared filesystem (read-only), and places what was read
    beside it."""
    from kubernetes import client as k8s

    env = []
    if inspection.describe_script is not None:
        encoded = base64.b64encode(inspection.describe_script.encode()).decode()
        env.append(k8s.V1EnvVar(name=DESCRIBE_ENV, value=encoded))
    stem = container.name.removesuffix(".sif")
    inspections = {kind: get_image_inspection_file(stem, kind) for kind in INSPECTIONS}
    service_user = k8s.V1SecurityContext(
        privileged=False,
        run_as_user=site.run_as_uid,
        run_as_group=site.run_as_gid,
        run_as_non_root=bool(site.run_as_uid),
        allow_privilege_escalation=False,
    )
    shared = k8s.V1VolumeMount(name="shared", mount_path=site.pvc_mount_path, sub_path=site.pvc_sub_path or None)
    shared_read_only = k8s.V1VolumeMount(
        name="shared", mount_path=site.pvc_mount_path, sub_path=site.pvc_sub_path or None, read_only=True
    )
    work = k8s.V1VolumeMount(name="work", mount_path=WORK_DIR)
    scratch = (
        k8s.V1ResourceRequirements(requests={"ephemeral-storage": site.ephemeral_storage})
        if site.ephemeral_storage
        else None
    )
    labels = {"app": LABEL, "compose-api-build": name}
    return k8s.V1Job(
        metadata=k8s.V1ObjectMeta(name=name, labels=labels),
        spec=k8s.V1JobSpec(
            backoff_limit=0,
            ttl_seconds_after_finished=3600,
            active_deadline_seconds=1800,
            template=k8s.V1PodTemplateSpec(
                metadata=k8s.V1ObjectMeta(labels=labels),
                spec=k8s.V1PodSpec(
                    restart_policy="Never",
                    node_selector={"vlan": "internal"},
                    security_context=k8s.V1PodSecurityContext(
                        fs_group=site.run_as_gid or None, supplemental_groups=list(site.supplemental_groups) or None
                    ),
                    init_containers=[
                        k8s.V1Container(
                            name="fetch",
                            image=site.image,
                            command=["/bin/bash", "-c", f'set -eu\ncp "{container}" {WORK_DIR}/image.sif\n'],
                            security_context=service_user,
                            resources=scratch,
                            volume_mounts=[shared_read_only, work],
                        ),
                        k8s.V1Container(
                            name=INSPECT_CONTAINER,
                            image=site.image,
                            command=["/bin/bash", "-c", _reread_setup() + inspect_script(inspection)],
                            env=env,
                            security_context=k8s.V1SecurityContext(privileged=True, run_as_user=0),
                            volume_mounts=[work],
                        ),
                    ],
                    containers=[
                        k8s.V1Container(
                            name="copy",
                            image=site.image,
                            command=["/bin/bash", "-c", "set -eu\n" + _publish_inspections(inspections)],
                            security_context=service_user,
                            volume_mounts=[shared, work],
                        )
                    ],
                    volumes=[
                        k8s.V1Volume(
                            name="shared",
                            persistent_volume_claim=k8s.V1PersistentVolumeClaimVolumeSource(claim_name=site.pvc_claim),
                        ),
                        k8s.V1Volume(name="work", empty_dir=k8s.V1EmptyDirVolumeSource()),
                    ],
                ),
            ),
        ),
    )


async def reread_shared(singularity_hash: str, inspection: Inspection, suffix: str, poll_seconds: float = 5.0) -> bool:
    """Run the read-back Job for the shared image ``singularity_hash`` and wait for it: whether it completed (what it
    read is then beside the image)."""
    site = BuildSite.from_settings(get_settings())
    container = get_slurm_singularity_container_file(singularity_hash=singularity_hash)
    name = f"reread-{singularity_hash[:12]}-{suffix.lower()[:5]}"
    builds = k8s_builds()
    await asyncio.to_thread(builds.create, reread_job(name, site, container, inspection))
    deadline = asyncio.get_running_loop().time() + 1860
    state = "running"
    while state == "running" and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(poll_seconds)
        state, why = await asyncio.to_thread(builds.state, name)
        if state == "failed":
            logger.warning(f"Read-back Job {name} failed: {why}")
    return state == "completed"


class K8sBuilds:
    """Create a build Job, read its state and its pods' logs (the API pod's service account, in its namespace)."""

    def __init__(self, namespace: str) -> None:
        from kubernetes import client as k8s
        from kubernetes import config as k8s_config

        try:
            k8s_config.load_incluster_config()  # type: ignore[no-untyped-call]
        except k8s_config.ConfigException:
            k8s_config.load_kube_config()  # type: ignore[no-untyped-call]
        self.namespace = namespace
        self.batch = k8s.BatchV1Api()
        self.core = k8s.CoreV1Api()

    def accounts_present(self, name: str) -> bool:
        """Whether the ConfigMap ``name`` is deployed in this namespace (missing: an artifact build fails at once)."""
        from kubernetes.client.exceptions import ApiException

        try:
            self.core.read_namespaced_config_map(name, self.namespace)
        except ApiException as e:
            if e.status == 404:
                return False
            raise
        return True

    def create(self, job: V1Job) -> V1Job:
        """The Job as created: with its uid, which its Secret's owner reference names."""
        created: V1Job = self.batch.create_namespaced_job(namespace=self.namespace, body=job)
        return created

    def create_secret(self, secret: V1Secret) -> None:
        self.core.create_namespaced_secret(namespace=self.namespace, body=secret)

    def delete(self, name: str) -> None:
        """The Job and its pods (and so its Secret, which it owns)."""
        self.batch.delete_namespaced_job(name=name, namespace=self.namespace, propagation_policy="Background")

    def state(self, name: str) -> tuple[str, str]:
        """`running`, `completed` or `failed`, and why when it failed. A Job whose pod cannot be created (refused by
        the namespace's admission policy, say) has no condition, only `FailedCreate` events: that is a failure too."""
        job = self.batch.read_namespaced_job_status(name=name, namespace=self.namespace)
        for condition in (job.status.conditions or []) if job.status else []:
            if condition.status == "True" and condition.type == "Complete":
                return "completed", ""
            if condition.status == "True" and condition.type == "Failed":
                return "failed", condition.message or condition.reason or ""
        if not (job.status and (job.status.active or job.status.succeeded or job.status.failed)):
            events = self.core.list_namespaced_event(
                namespace=self.namespace, field_selector=f"involvedObject.name={name},reason=FailedCreate"
            )
            if events.items:
                return "failed", events.items[-1].message or "the build pod could not be created"
        return "running", ""

    def logs(self, name: str) -> str:
        """The build's pods' logs, every container in the order they run, for the build log route and failures."""
        pods = self.core.list_namespaced_pod(namespace=self.namespace, label_selector=f"compose-api-build={name}")
        out: list[str] = []
        for pod in pods.items:
            pod_name = pod.metadata.name if pod.metadata is not None else None
            if not pod_name:
                continue
            spec = pod.spec
            # every container, in the order they run: a build's clone, build and copy, or an artifact Job's fence,
            # extract, convert and copy (a step's own `builder artifact:` line is the reason a conversion failed)
            ordered = [c.name for c in [*(spec.init_containers or []), *(spec.containers or [])]] if spec else []
            for container in ordered:
                try:
                    text = self.core.read_namespaced_pod_log(
                        name=pod_name, namespace=self.namespace, container=container, tail_lines=400
                    )
                except Exception as e:  # a container that never started has no log
                    text = f"({type(e).__name__}: {e})"
                out.append(f"== {pod_name} / {container} ==\n{text}")
        return "\n".join(out)

    def container_log(self, name: str, container: str) -> str:
        """One container's whole log, from the Job's newest pod ("" when it has none)."""
        pods = self.core.list_namespaced_pod(namespace=self.namespace, label_selector=f"compose-api-build={name}")
        pod = next((p for p in reversed(pods.items) if p.metadata is not None and p.metadata.name), None)
        if pod is None or pod.metadata is None or pod.metadata.name is None:
            return ""
        # a container that never started (a step after a failed one) has no log: its state says so, and reading it
        # would raise
        status = pod.status
        statuses = [
            *((status.init_container_statuses or []) if status else []),
            *((status.container_statuses or []) if status else []),
        ]
        started = any(
            s.name == container
            and s.state is not None
            and (s.state.running is not None or s.state.terminated is not None)
            for s in statuses
        )
        if not started:
            return ""
        log: str = self.core.read_namespaced_pod_log(
            name=pod.metadata.name, namespace=self.namespace, container=container
        )
        return log


_builds: K8sBuilds | None = None


def k8s_builds() -> K8sBuilds:
    global _builds
    if _builds is None:
        _builds = K8sBuilds(get_settings().build_k8s_namespace)
    return _builds


class K8sPoller:
    """The monitor's view of build Jobs (docs/plan-environment-builds.md, E2): each Job's state as a SlurmJob."""

    async def states(self, external_ids: list[str]) -> dict[str, SlurmJob]:
        builds = k8s_builds()
        found: dict[str, SlurmJob] = {}
        for name in external_ids:
            try:
                state, _why = await asyncio.to_thread(builds.state, name)
            except Exception as e:
                if getattr(e, "status", None) == 404:  # the Job is gone (expired, deleted): it cannot finish now
                    state = "failed"
                else:
                    raise
            found[name] = SlurmJob(
                job_id=0, name=name, account="k8s", user_name="k8s", job_state=_JOB_STATES[state],
                end_time=None if state == "running" else datetime.datetime.now().isoformat(timespec="seconds"),
            )  # fmt: skip
        return found


_JOB_STATES = {"running": "RUNNING", "completed": "COMPLETED", "failed": "FAILED"}


def job_name(simulator_version: SimulatorVersion, suffix: str) -> str:
    return f"build-{simulator_version.container_def_hash[:12]}-{suffix.lower()[:5]}"


_describe_scripts: dict[str, str] = {}


async def describe_script() -> str | None:
    """process-bigraph-lang's describe script at the commit ``environments.yaml`` pins, fetched once; None when it
    cannot be fetched (the build then lists the installed packages only)."""
    import httpx

    from compose_api.registry.environments import load_environments

    url = load_environments().describe.raw_url
    if url not in _describe_scripts:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(url)
                response.raise_for_status()
        except httpx.HTTPError as e:
            logger.warning(f"The describe script could not be fetched ({url}): {e}")
            return None
        _describe_scripts[url] = response.text
    return _describe_scripts[url]


async def inspection_of(version: EnvironmentVersion) -> Inspection | None:
    """How to read back a version's image: its Python and module roots. A composed version (runtime contract 2) is
    entered through pixi's activation and provides its own entries' roots, so a mash-up, which ``environments.yaml``
    does not list, is read back too; another version takes both from its environment there (None when it is not
    listed). A prebuilt manifest names the image; a shared one, the version."""
    from compose_api.environments import pixi
    from compose_api.environments.contents import version_roots
    from compose_api.registry.environments import load_environments, module_roots

    spec = next((e for e in load_environments().environments if e.name == version.environment), None)
    composed = version.runtime_contract == pixi.RUNTIME_CONTRACT
    if spec is None and not composed:
        return None
    roots = tuple(version_roots(version)) if composed else tuple(module_roots(version.environment))
    # a composed image is entered through pixi's activation, whatever the environment's other versions use
    python = pixi.PYTHON if composed else tuple(spec.python if spec is not None else ())
    return Inspection(
        python=python,
        roots=roots,
        environment=version.environment,
        label=version.image or version.label,
        describe_script=await describe_script() if roots else None,
    )


async def inspection_for(simulator_version: SimulatorVersion) -> Inspection | None:
    """How to read back the image of an environment version's simulator; None for a simulator no version names."""
    from compose_api.dependencies import get_database_service  # late: dependencies imports the simulation modules

    database_service = get_database_service()
    if database_service is None:
        return None
    version = await database_service.get_environments_db().of_simulator(simulator_version.database_id)
    return await inspection_of(version) if version is not None else None


async def files_for(simulator_version: SimulatorVersion) -> dict[str, str] | None:
    """The files a composed version's definition copies in, for its simulator's build (None for any other)."""
    from compose_api.dependencies import get_database_service  # late: dependencies imports the simulation modules
    from compose_api.environments.service import build_files

    database_service = get_database_service()
    if database_service is None:
        return None
    return await build_files(database_service, simulator_version.database_id)


async def private_build_for(simulator_version: SimulatorVersion, files: dict[str, str] | None) -> PrivateBuild | None:
    """What the build of a private repository's version needs (None for any other simulator): its recorded entries
    say which repositories are private (``source_credentials.private_sources``), whatever the manifest says now."""
    from compose_api.dependencies import get_database_service  # late: dependencies imports the simulation modules
    from compose_api.environments.pixi import LOCK_FILE

    database_service = get_database_service()
    if database_service is None or not files:
        return None
    version = await database_service.get_environments_db().of_simulator(simulator_version.database_id)
    spec = (version.spec if version is not None else None) or {}
    sources = private_sources(spec.get("entries") or [])
    if not sources:
        return None
    return PrivateBuild(sources=sources, pixi_image=str(spec["pixi_image"]), lock=files[LOCK_FILE])


async def submit_build(simulator_version: SimulatorVersion, hpc_db: HPCDatabaseService, suffix: str) -> HpcRun:
    """Create the build Job, carrying the definition, and record it as the simulator's build run: backend ``k8s``,
    external id the Job's name; the monitor polls it. An environment version's image is read back once built; a
    private repository's version is given a token for its repositories, in the Job's Secret, when its build starts."""
    if is_archive_definition(simulator_version.container_def):
        # a private build's docker-archive is converted from its artifact, never built from its text (step 6)
        raise RuntimeError("a docker-archive definition is converted from its artifact: it is never built")
    site = BuildSite.from_settings(get_settings())
    container = get_slurm_singularity_container_file(singularity_hash=simulator_version.container_def_hash)
    name = job_name(simulator_version, suffix)
    inspection = await inspection_for(simulator_version)
    files = await files_for(simulator_version)
    private = await private_build_for(simulator_version, files)
    token = await token_for(private.sources, BUILD_TOKEN_LIFETIME_SECONDS) if private is not None else None
    job = build_job(name, site, simulator_version.container_def.representation, container, inspection, files, private)
    await _create(k8s_builds(), name, job, token)
    logger.info("Submitted container build %s as a Kubernetes Job (-> %s)", name, container)
    return await hpc_db.insert_hpcrun(
        slurmjobid=None, job_type=JobType.BUILD_CONTAINER, ref_id=simulator_version.database_id,
        correlation_id=f"build_container-{name}", backend="k8s", external_id=name,
    )  # fmt: skip


async def submit_artifact(
    simulator_version: SimulatorVersion, record: dict[str, Any], staging: Path, hpc_db: HPCDatabaseService, suffix: str
) -> HpcRun:
    """Create the artifact Job for a private build's image (`artifact_job`) and record it as the simulator's build run,
    so the monitor polls it like a build. The Job opens the zip the API staged in ``staging``; it holds no token."""
    settings = get_settings()
    site = BuildSite.from_settings(settings)
    name = conversion_name(simulator_version, suffix)
    job = artifact_job(
        name,
        site,
        staging=staging,
        sha256=str(record["image_sha256"]),
        image_bytes=int(record["image_bytes"]),
        max_bytes=settings.builder_artifact_max_bytes,
        final=Path(get_slurm_singularity_container_file(singularity_hash=simulator_version.container_def_hash)),
        artifact_image=settings.build_k8s_artifact_image,
        accounts_configmap=settings.build_k8s_accounts_configmap,
    )
    await asyncio.to_thread(k8s_builds().create, job)
    logger.info("Submitted artifact conversion %s as a Kubernetes Job", name)
    return await hpc_db.insert_hpcrun(
        slurmjobid=None, job_type=JobType.BUILD_CONTAINER, ref_id=simulator_version.database_id,
        correlation_id=f"build_container-{name}", backend="k8s", external_id=name,
    )  # fmt: skip


async def wait_for_build(run: HpcRun, hpc_db: HPCDatabaseService) -> HpcRun:
    """Wait for the monitor to see the build finish (`builds.wait_for_run`); on failure, the pods' logs too."""
    try:
        return await wait_for_run(run, hpc_db)
    except BuildFailedError as e:
        try:
            logs = await asyncio.to_thread(k8s_builds().logs, run.external_id or "")
        except Exception as le:
            logs = f"(no logs: {type(le).__name__}: {le})"
        raise BuildFailedError(f"{e}\n{logs[-4000:]}") from e


async def build_and_wait(simulator_version: SimulatorVersion, hpc_db: HPCDatabaseService, suffix: str) -> HpcRun:
    return await wait_for_build(await submit_build(simulator_version, hpc_db, suffix), hpc_db)
