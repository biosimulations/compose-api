"""A builder version with a private entry, built in this cluster's sandbox (docs/plan-builder-versions.md, "Private
entries (step 3)"; the Job: `simulation/build_sandbox.py`).

It goes as a builder version built on GitHub goes, its run a Job in the sandbox instead of a workflow run: `resolving`
while the Job builds it (its `builder` record names the Job, ``{"place": "sandbox", "run_id": <Job>}``), then, once the
Job has placed its image, given that image's simulator, the lock it claims and its read-back, judged as a run's report
is (`builder.judged`), and made `building` in the same one step (`take_builder_report`); then its image is found where
the Job placed it (`lifecycle.pull_builder_version`: never built here, B4a) and it is `ready`. Everything the GitHub
route keeps holds for it: restricted to its maker, never the default, its read-back and lock its build's claims, held
to its maker's cap, failed at `builder_run_deadline_seconds`.

Its image's simulator is made before the Job, from a definition that names the version and is never built
(``sandbox_definition``), so the path the Job writes the image to is this service's choice, and no other version's.
"""

import asyncio
import hashlib
import logging
import uuid
from typing import Any

from pydantic import ValidationError

from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService
from compose_api.db.services.environments_db import BuilderBuild, ReportOutcome
from compose_api.environments import builder, pixi, source_credentials
from compose_api.simulation import builds
from compose_api.simulation.build_k8s import BuildSite, PrivateBuild, _create, inspection_of, sandbox_builds
from compose_api.simulation.build_sandbox import LOCK_KIND, TAKEN, SandboxSite, sandbox_job
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr
from compose_api.simulation.hpc_utils import (
    get_image_inspection_file,
    get_singularity_hash,
    get_slurm_singularity_container_file,
)
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState

logger = logging.getLogger(__name__)

PLACE = "sandbox"
#: how often a build this process started is asked after (the periodic watch, `watch`, covers a restart)
POLL_SECONDS = 15.0
CLONE = "clone"
#: the versions whose Job this process follows (``start``): ``watch`` leaves them to it
_following: set[int] = set()


def in_sandbox(version: EnvironmentVersion) -> bool:
    """Whether the version is a builder version built in the sandbox."""
    recorded = (version.spec or {}).get("builder")
    return isinstance(recorded, dict) and recorded.get("place") == PLACE


def sandbox_definition(version: EnvironmentVersion) -> ContainerizationFileRepr:
    """The definition naming the version's sandbox-built image: never built (a builder version's image is only found,
    B4a), only hashed, so its simulator, and the path its image is placed at, are the version's own: it names the
    version by its id, and the workspace and runner it is built from."""
    recorded = version.spec or {}
    representation = (
        "# A builder version built in compose-api's sandbox (docs/plan-builder-versions.md, step 3): its image is\n"
        "# assembled there, never built from this definition, which names it.\n"
        "Bootstrap: oci-archive\n"
        f"From: compose-api-sandbox/version-{version.database_id}\n\n"
        "%labels\n"
        f"    org.biosimulations.compose.version {version.label}\n"
        f"    org.biosimulations.compose.pixi-toml.sha256 {_sha256(recorded['pixi_toml'])}\n"
        f"    org.biosimulations.compose.runner.sha256 {_sha256(recorded['runner'])}\n"
    )
    return ContainerizationFileRepr(
        representation=representation, containerization_engine=ContainerizationEngine.APPTAINER
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def job_name(simulator: SimulatorVersion) -> str:
    return f"sandbox-{simulator.container_def_hash[:12]}-{uuid.uuid4().hex[:5]}"


async def start(database_service: DatabaseService, version: EnvironmentVersion) -> None:
    """Start a new sandbox version's build, as a task of its own, then follow it to its end (``follow``); the version
    fails, saying why, if it cannot be started."""
    environments_db = database_service.get_environments_db()
    # followed from before its Job is recorded on it: `watch` never takes the moment between the record and the Job
    # for a Job that is gone
    _following.add(version.database_id)
    try:
        try:
            started = await _submit(database_service, version)
        except Exception as e:
            logger.exception(f"The sandbox build of {version.label} could not be started")
            await environments_db.set_failure(version.database_id, f"its build could not be started: {e}")
            return
        if started is None:
            logger.warning("The sandbox build of %s was not started again: it has one", version.label)
            return
        name, token = started
        logger.info("The build of %s is the sandbox Job %s", version.label, name)
        await follow(database_service, version, name, token)
    finally:
        _following.discard(version.database_id)


async def _submit(database_service: DatabaseService, version: EnvironmentVersion) -> tuple[str, str | None] | None:
    """The version's simulator made, its Job recorded on it (only while it awaits none), then the Job created, with a
    token of its own when it reads private repositories: the Job's name and that token; None when the version has a
    Job already, or no longer awaits one."""
    settings = get_settings()
    recorded = version.spec or {}
    definition = sandbox_definition(version)
    simulator_db = database_service.get_simulator_db()
    async with simulator_db.container_lock(get_singularity_hash(definition)):
        simulator = await builds.simulator_for(simulator_db, definition)
    name = job_name(simulator)
    run = {"place": PLACE, "run_id": name, "simulator_id": simulator.database_id}
    if not await database_service.get_environments_db().set_builder_run(version.database_id, run):
        return None
    sources = source_credentials.private_sources(recorded["entries"])
    private = PrivateBuild(sources, recorded["pixi_image"], lock="") if sources else None
    variables, entrypoint = pixi.image_config(
        list(recorded.get("types", [])),
        list(recorded.get("run_environment", [])),
        dict(recorded.get("image_environment", {})),
    )
    job = sandbox_job(
        name,
        BuildSite.from_settings(settings),
        SandboxSite.from_settings(settings),
        pixi_image=recorded["pixi_image"],
        toml=recorded["pixi_toml"],
        runner=recorded["runner"],
        variables=variables,
        entrypoint=entrypoint,
        container=get_slurm_singularity_container_file(simulator.container_def_hash),
        inspection=await inspection_of(version),
        private=private,
    )
    token = None
    try:
        # minted last, for this Job alone, and revoked if the Job is not made
        token = await source_credentials.fresh_token_for(sources) if sources else None
        await _create(sandbox_builds(), name, job, token)
    except BaseException:
        if token is not None:
            await source_credentials.revoke(token)
        raise
    return name, token


async def follow(database_service: DatabaseService, version: EnvironmentVersion, name: str, token: str | None) -> None:
    """Follow the Job ``name`` this process started to its end: its token revoked as soon as its clone has ended (or
    the Job has), then what it placed taken (``take``), or the version failed with why it did not. Bounded by the
    Job's own deadline; a restart leaves the rest to ``watch``."""
    jobs = sandbox_builds()
    deadline = asyncio.get_running_loop().time() + BuildSite.from_settings(get_settings()).timeout_seconds + 300
    try:
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(POLL_SECONDS)
            if token is not None and await asyncio.to_thread(_container_ended, name, CLONE):
                await source_credentials.revoke(token)
                token = None
            state, why = await asyncio.to_thread(jobs.state, name)
            if state != "running":
                await _ended(database_service, version, name, state, why)
                return
    finally:
        if token is not None:
            await source_credentials.revoke(token)


def _container_ended(name: str, container: str) -> bool:
    """Whether the Job's pod's ``container`` has ended, or the pod has. False while it has no pod yet (one the quota
    holds back): its clone has not run."""
    jobs = sandbox_builds()
    pods = jobs.core.list_namespaced_pod(namespace=jobs.namespace, label_selector=f"compose-api-build={name}")
    for pod in pods.items:
        statuses = (pod.status.init_container_statuses or []) if pod.status else []
        for status in statuses:
            if status.name == container and status.state is not None and status.state.terminated is not None:
                return True
        if pod.status is not None and pod.status.phase in ("Succeeded", "Failed"):
            return True
    return False


async def _ended(
    database_service: DatabaseService, version: EnvironmentVersion, name: str, state: str, why: str
) -> None:
    environments_db = database_service.get_environments_db()
    if state == "completed":
        await take(database_service, version, name)
        return
    try:
        logs = await asyncio.to_thread(sandbox_builds().logs, name)
    except Exception as e:
        logs = f"(no logs: {type(e).__name__}: {e})"
    # the log is the build's own output: kept as one escaped value, never as lines of this service's log
    logger.warning("The sandbox build %s of %s failed: %s; its log ends %r", name, version.label, why, logs[-4000:])
    failure = f"its build failed in the sandbox ({name}): {why or 'see its log'}"
    if await environments_db.fail_builder_run(version.database_id, name, failure):
        logger.warning("%s failed: %s", version.label, failure)
        simulator_id = ((version.spec or {}).get("builder") or {}).get("simulator_id")
        simulator = await database_service.get_simulator_db().get_simulator(int(simulator_id or 0))
        if simulator is not None:  # whatever it placed before it failed
            await asyncio.to_thread(_discard, simulator)


def _read(simulator: SimulatorVersion, kind: str) -> str | None:
    """A file the Job placed beside the image: None when it placed none (or it cannot be read as text)."""
    from compose_api.simulation import images

    path = images.internal_path(str(get_image_inspection_file(simulator.container_def_hash, kind)))
    if path is None:
        return None
    try:
        if path.stat().st_size > builder.MAX_REPORT_BYTES:
            return None
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _discard(simulator: SimulatorVersion) -> None:
    """What a Job placed (its image, and the files beside it), removed: the images folder holds every version's image,
    and a builder could otherwise fill it with versions that fail. Only for a version that failed: its simulator names
    that version alone (`sandbox_definition`), so nothing else uses them."""
    from compose_api.simulation import images

    stem = simulator.container_def_hash
    for location in (get_slurm_singularity_container_file(stem), *(get_image_inspection_file(stem, k) for k in TAKEN)):
        path = images.internal_path(str(location))
        if path is not None:
            path.unlink(missing_ok=True)


async def _refuse(
    database_service: DatabaseService, version: EnvironmentVersion, name: str, simulator: SimulatorVersion, why: str
) -> None:
    """The version failed for what its Job left (``why``), and what it left removed; neither if the version no longer
    awaits that Job (another take of it, in another process, may have taken those files)."""
    if await database_service.get_environments_db().fail_builder_run(version.database_id, name, why):
        await asyncio.to_thread(_discard, simulator)


async def take(database_service: DatabaseService, version: EnvironmentVersion, name: str) -> None:
    """What the Job ``name`` placed, taken as a run's report is: its read-back judged, its lock the build's claim,
    given to the version, made `building`, in one step only a version still awaiting that Job takes; then its image
    is found (`lifecycle.pull_builder_version`). A Job that placed no lock fails the version."""
    from compose_api.environments import lifecycle

    environments_db = database_service.get_environments_db()
    recorded: dict[str, Any] = (version.spec or {}).get("builder") or {}
    simulator = await database_service.get_simulator_db().get_simulator(int(recorded.get("simulator_id", 0)))
    if simulator is None:
        await environments_db.fail_builder_run(version.database_id, name, "its build's image has no simulator")
        return
    files = {kind: text for kind in TAKEN if (text := await asyncio.to_thread(_read, simulator, kind)) is not None}
    lock_text = files.pop(LOCK_KIND, None)
    if not lock_text:
        await _refuse(database_service, version, name, simulator, f"its build in the sandbox ({name}) left no lock")
        return
    try:
        claims = builder.BuildClaims(lock=lock_text, read_back=files)
        read = await asyncio.to_thread(builder.judged, version, claims)
    except ValidationError as e:
        wrong = builder.what_is_wrong(e, builder.BuildClaims)
        why = f"its build in the sandbox ({name}) left files that cannot be taken: {wrong}"
        await _refuse(database_service, version, name, simulator, why)
        return
    except builder.ReportError as e:
        why = f"its build in the sandbox ({name}) left a read-back that cannot be taken: {e}"
        await _refuse(database_service, version, name, simulator, why)
        return
    lock = pixi.PixiLock(claims.lock)
    build = BuilderBuild(
        simulator_id=simulator.database_id,
        image=None,
        lock=lock.text,
        lock_sha256=lock.sha256,
        installed=read.installed,
        interfaces=read.interfaces,
        findings=read.findings,
    )
    outcome, stood = await environments_db.take_builder_report(version.database_id, name, build)
    if outcome != ReportOutcome.TAKEN or stood is None:
        logger.warning("The sandbox build %s of %s was not taken: %s", name, version.label, outcome)
        if stood is not None and stood.state == VersionState.FAILED:  # failed meanwhile: its files are no one's
            await asyncio.to_thread(_discard, simulator)
        return
    await lifecycle.pull_builder_version(stood, simulator)


async def watch(database_service: DatabaseService) -> None:
    """One pass over the sandbox versions that await their Job, for those no process follows (a restart's): each whose
    Job has ended is taken or failed, as ``follow`` would. A Job gone (expired, deleted) fails its version. The
    deadline (`builder.watch_runs`) holds as for any builder version."""
    for version in await database_service.get_environments_db().builder_versions_awaiting():
        if not in_sandbox(version) or version.database_id in _following:
            continue
        name = str((version.spec or {})["builder"]["run_id"])
        try:
            state, why = await asyncio.to_thread(sandbox_builds().state, name)
        except Exception as e:
            if getattr(e, "status", None) != 404:
                logger.warning("The sandbox Job %s of %s could not be asked after: %s", name, version.label, e)
                continue
            state, why = "failed", "its Job is gone"
        if state != "running":
            await _ended(database_service, version, name, state, why)
