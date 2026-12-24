"""A composed version's life after it is created: locked, built, read back, its compliance cases started; and a
mash-up made for a run that no environment covers (docs/plan-environment-composition.md, steps 4, 5b and 7b).

The administrator's routes (``api/routers/registry.py``) and the run route (``api/routers/simulation.py``) both use
these. The services are looked up through ``compose_api.dependencies`` when called, as the routes' own are.
"""

import asyncio
import datetime
import hashlib
import logging
import random
import string
from collections.abc import Coroutine
from typing import Any

from compose_api import dependencies
from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService
from compose_api.environments import builder, compliance_runs
from compose_api.environments import service as environment_service
from compose_api.environments.artifact_conversion import ImageUnavailable, sweep_stale
from compose_api.environments.contents import inspect_prebuilt_version, inspect_shared_version, record_contents
from compose_api.environments.source_credentials import SourceCredentialsError
from compose_api.registry.access import usable
from compose_api.registry.environments import EnvironmentSpec, load_environments
from compose_api.registry.manifest import HPC_MINIMUM_LEVEL, Manifest, load_manifest
from compose_api.simulation import handlers
from compose_api.simulation.models import (
    EnvironmentVersion,
    NewEnvironmentVersion,
    NewMashUpVersion,
    SimulatorVersion,
    VersionState,
)

logger = logging.getLogger(__name__)

#: at most this many mash-ups are locked or built at once (D7.5); more wait for one to finish
MAX_MASH_UP_BUILDS = 2
#: their versions in these states count against that (not a builder version's: `_builds_under_way`)
_UNDER_WAY = frozenset({VersionState.RESOLVING, VersionState.BUILDING})


def _suffix() -> str:
    return "".join(random.choices(string.hexdigits, k=7))  # noqa: S311 a name, not a secret


async def build_version(version: EnvironmentVersion, simulator: SimulatorVersion) -> None:
    """Make the version's image available through the run path's own function; its state follows the outcome
    (`finish_build`). Of two builds of one version at once (a version asked for again while building, or a builder
    version's pull resumed), one makes it `ready` (the first to succeed, even after the other failed), and only that
    one reads it back and starts its compliance cases; a version retired meanwhile stays so."""
    database_service = dependencies.get_required_database_service()
    environments_db = database_service.get_environments_db()
    try:
        await handlers.ensure_image(
            simulator,
            database_service=database_service,
            simulation_service_slurm=dependencies.get_required_simulation_service(),
            job_monitor=dependencies.get_required_job_monitor(),
            random_string=_suffix(),
        )
    except SourceCredentialsError as e:  # nothing was built; its page, and a mash-up's 409, say why
        logger.exception(f"The build of {version.label} could not read its private repositories")
        why = f"its build could not read its repositories: {e}"
        await environments_db.finish_build(version.database_id, VersionState.FAILED, why)
        return
    except ImageUnavailable as e:
        logger.exception(f"The image of {version.label} (simulator {simulator.database_id}) cannot be made")
        await environments_db.finish_build(version.database_id, VersionState.FAILED, str(e))
        return
    except handlers.PullOnlyError:
        logger.exception(f"The image of {version.label} (simulator {simulator.database_id}) could not be pulled")
        why = (
            "its image could not be pulled, and a builder version's image is never built here (a builder repository's "
            "package must be public: an administrator makes it public once, after its first run)"
        )
        await environments_db.finish_build(version.database_id, VersionState.FAILED, why)
        return
    except Exception:
        logger.exception(f"The image of {version.label} (simulator {simulator.database_id}) failed")
        await environments_db.finish_build(version.database_id, VersionState.FAILED)
        return
    if not await environments_db.finish_build(version.database_id, VersionState.READY):
        logger.info(f"{version.label} was ready or retired when its image was made available: left as it is")
        return
    logger.info(f"{version.label} is ready")
    await read_back(version)
    await start_compliance(version)


# --- a builder version's pull (docs/plan-builder-versions.md, step 2) ------------------------------------------------

#: the versions whose image this process is pulling (`pull_builder_version`) or building (`build_once`)
_pulling: set[int] = set()
#: the versions this process is taking up again from `resolving` (`finish_resolving`)
_resolving: set[int] = set()
#: the tasks `resume_builder_pulls` and `start_build` started, held until they end (a task held only by its loop
#: may be collected)
_resumed: set[asyncio.Task[None]] = set()


async def pull_builder_version(version: EnvironmentVersion, simulator: SimulatorVersion) -> None:
    """Pull a builder version's image (`build_version`: only pulled, B4a), unless this process is pulling it already:
    started by the report that gave the version its image, and again by `resume_builder_pulls`."""
    if version.database_id in _pulling:
        return
    _pulling.add(version.database_id)
    try:
        await build_version(version, simulator)
    finally:
        _pulling.discard(version.database_id)


async def resume_builder_pulls(database_service: DatabaseService) -> list[asyncio.Task[None]]:
    """Pull again, in the background, the image of each builder version left `building` that this process is not
    pulling: one whose pull a restart cut short, between its run's report and the pull's end. A pull of it under way
    in another process is waited for, not repeated (`handlers.ensure_image` holds the image's lock across processes),
    and the version is made `ready`, and its compliance started, once (`build_version`). The pulls started."""
    started: list[asyncio.Task[None]] = []
    for version in await database_service.get_environments_db().builder_versions_building():
        if version.database_id in _pulling or version.simulator_id is None:
            continue
        simulator = await database_service.get_simulator_db().get_simulator(version.simulator_id)
        if simulator is None:
            logger.warning(f"{version.label} is building, but its simulator {version.simulator_id} is gone")
            continue
        logger.info(f"Pulling {version.label}'s image again: no pull of it is under way here")
        task = asyncio.create_task(pull_builder_version(version, simulator))
        _resumed.add(task)
        task.add_done_callback(_resumed.discard)
        started.append(task)
    return started


async def watch_builder_versions(database_service: DatabaseService) -> None:
    """One pass over the builder versions not yet done, so none is left waiting: those a restart left `building` are
    pulled again (`resume_builder_pulls`), and those awaiting a run that will not report fail (`builder.watch_runs`,
    which asks GitHub). What a restart cut short of a mash-up made for a run is taken up again (`resume_mash_ups`).
    Each step is tried whatever the others did."""
    for step in (resume_builder_pulls, builder.watch_runs, resume_mash_ups):
        try:
            await step(database_service)
        except Exception:
            logger.exception(f"Watching the builder versions: {step.__name__} failed")


async def build_once(version: EnvironmentVersion, simulator: SimulatorVersion) -> None:
    """`build_and_export` a version made for a run, unless this process is building it already."""
    if version.database_id in _pulling:
        return
    _pulling.add(version.database_id)
    try:
        await build_and_export(version, simulator)
    finally:
        _pulling.discard(version.database_id)


def start_build(version: EnvironmentVersion, simulator: SimulatorVersion) -> asyncio.Task[None]:
    """`build_once` in a task of its own: for a held version, whose run is refused, and a request's background tasks
    are dropped when it fails."""
    return _in_a_task(build_once(version, simulator))


async def resume_mash_ups(database_service: DatabaseService) -> list[asyncio.Task[None]]:
    """Take up what a restart cut short of the mash-up versions made for runs: one left `resolving` is locked and built
    (`finish_resolving`); one left `building` is built; one left `ready` has the compliance cases with no run started.
    Nothing else would: no run may use a held version, and a `resolving` or `building` one holds a slot
    (`MAX_MASH_UP_BUILDS`). The tasks started."""
    environments_db = database_service.get_environments_db()
    started: list[asyncio.Task[None]] = []
    for record in await environments_db.environments():
        if record.kind != "mash-up":
            continue
        for version in await environments_db.list_versions(record.name):
            if not (version.spec or {}).get("made_for_run") or version.database_id in _pulling:
                continue
            if version.state == VersionState.RESOLVING and version.database_id not in _resolving:
                started.append(_in_a_task(finish_resolving(database_service, version)))
            elif version.state == VersionState.BUILDING and version.simulator_id is not None:
                simulator = await database_service.get_simulator_db().get_simulator(version.simulator_id)
                if simulator is None:
                    logger.warning(f"{version.label} is building, but its simulator {version.simulator_id} is gone")
                    continue
                logger.info(f"Building {version.label} again: no build of it is under way here")
                started.append(start_build(version, simulator))
            elif version.state == VersionState.READY:
                await start_compliance(version)
    return started


async def resolve_made_for_run(
    database_service: DatabaseService, version: EnvironmentVersion
) -> tuple[EnvironmentVersion, SimulatorVersion] | None:
    """`resolve_composed` under the version's lock, held across API processes and freed if the holder dies: None when
    it did not resolve, or another process resolved it first."""
    async with database_service.get_simulator_db().container_lock(f"resolve:{version.database_id}"):
        current = await database_service.get_environments_db().get_version(version.database_id)
        if current is None or current.state != VersionState.RESOLVING:
            return None
        return await environment_service.resolve_composed(database_service, current, _suffix())


async def finish_resolving(database_service: DatabaseService, version: EnvironmentVersion) -> None:
    """Lock and build a mash-up version whose request ended before its lock did. While that request is still locking it,
    in this process or another, this waits and then finds nothing to do."""
    _resolving.add(version.database_id)
    try:
        resolved = await resolve_made_for_run(database_service, version)
    finally:
        _resolving.discard(version.database_id)
    if resolved is None:
        return
    built, simulator = resolved
    if built.restricted_to is None:  # nothing combined: the default at once, as `mash_up_for` does
        await database_service.get_environments_db().set_default(built.environment, built.database_id)
    await build_once(built, simulator)


def _in_a_task(work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Run ``work`` in a task that is held until it ends, and cancelled at shutdown (`stop_resumed_pulls`)."""
    task = asyncio.create_task(work)
    _resumed.add(task)
    task.add_done_callback(_resumed.discard)
    return task


async def stop_resumed_pulls() -> None:
    """Cancel the pulls and builds started in tasks of their own, and wait for them: at shutdown, before the services
    they use are closed, so none ends by failing its version for want of them. One cut short leaves its version
    `building`, to be started again at the next start."""
    resumed = list(_resumed)
    for task in resumed:
        task.cancel()
    await asyncio.gather(*resumed, return_exceptions=True)


async def watch_builder_versions_periodically(database_service: DatabaseService, interval_seconds: float) -> None:
    """`watch_builder_versions` at startup, then every ``interval_seconds``, each pass followed by the sweep of the
    staging folders a cancelled conversion left (no Job can still be reading them): a leftover waits for no private
    build. A failed pass is logged and the next one tried."""
    while True:
        try:
            await watch_builder_versions(database_service)
        except Exception:
            logger.exception("Watching the builder versions failed")
        await sweep_stale()
        await asyncio.sleep(interval_seconds)


async def start_compliance(version: EnvironmentVersion, *, again: bool = False) -> None:
    """Run the cases of a composed version's entries in it (step 5b): those with no run there yet, or with ``again``
    every one. Never fails the version: an entry whose cases did not run stays untested there."""
    try:
        await compliance_runs.start(dependencies.get_required_database_service(), version, missing_only=not again)
    except Exception:
        logger.exception(f"The compliance cases of {version.label} could not be started")


async def resolve_and_build(version: EnvironmentVersion) -> None:
    """Lock a composed version, then build its image as any version's (``build_version``)."""
    database_service = dependencies.get_required_database_service()
    suffix = _suffix()
    try:
        resolved = await environment_service.resolve_composed(database_service, version, suffix)
    except Exception:
        logger.exception(f"Resolving {version.label} failed")
        await database_service.get_environments_db().set_failure(
            version.database_id, "resolving failed unexpectedly; see the service log"
        )
        return
    if resolved is None:
        logger.info(f"{version.label} did not resolve")
        return
    await build_and_export(*resolved, suffix=suffix)


async def build_and_export(version: EnvironmentVersion, simulator: SimulatorVersion, suffix: str | None = None) -> None:
    """Build a resolved version, then offer its uv form if it has one."""
    await build_version(version, simulator)
    if await environment_service.export_uv(dependencies.get_required_database_service(), version, suffix or _suffix()):
        logger.info(f"{version.label} has a uv form")


async def read_back(version: EnvironmentVersion, reread: bool = False) -> None:
    """Store what the version's image installed and provides: left beside a built image by its build (or, with
    ``reread``, by a Job that reads the built image again), or read from a pulled (prebuilt) one by a Job of its own.
    Never fails the version. A builder's version, or image, is not read here: reading imports its code, and its
    read-back is its run's (`builder.from_builder`)."""
    database_service = dependencies.get_required_database_service()
    k8s = get_settings().build_backend == "k8s"
    try:
        if await builder.from_builder(database_service, version):
            logger.info(f"{version.label}'s image is a builder version's: only that version's run reads it back")
            return
        if version.image is not None:
            recorded = k8s and await inspect_prebuilt_version(database_service, version)
        elif reread:
            recorded = k8s and await inspect_shared_version(database_service, version)
        else:
            recorded = await record_contents(database_service, version)
    except Exception:
        logger.exception(f"Reading back {version.label} failed")
        return
    if not recorded:
        logger.info(f"Nothing was read back from {version.label}'s image")


# --- mash-ups (step 7b; D7.4 to D7.7) --------------------------------------------------------------------------------


class MashUpError(Exception):
    """A mash-up cannot be made or used for this run: why, and the HTTP status that says so."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def mash_up_name(entries: set[str]) -> str:
    """``mash-<10 hex>``: the identity of a mash-up is its set of entries (D7.6)."""
    return "mash-" + hashlib.sha256(",".join(sorted(entries)).encode()).hexdigest()[:10]


def composable(entries: set[str], manifest: Manifest) -> list[str]:
    """Why these entries cannot be composed into a mash-up (empty when they can): each must say how it installs, and a
    component must be `tested` (D7.4). A library's level gates nothing, as in a declared environment (libvcell is
    `listed` in registry_env): what runs is a component's classes."""
    by_id = {e.id: e for e in manifest.entries}
    problems = []
    for entry_id in sorted(entries):
        entry = by_id.get(entry_id)
        if entry is None:
            problems.append(f"no registry entry {entry_id!r}")
        elif entry.install is None and not entry.conda:
            problems.append(f"`{entry_id}` cannot be composed yet: it does not say how it installs")
        elif entry.kind == "component" and not entry.level.at_least(HPC_MINIMUM_LEVEL):
            problems.append(f"`{entry_id}` is at level `{entry.level}`; a mash-up needs `{HPC_MINIMUM_LEVEL}`")
    return problems


def _mash_up_spec(name: str, entries: set[str]) -> EnvironmentSpec:
    """A mash-up as a composition: its entries, on the shared environment's Python."""
    shared = next(e for e in load_environments().environments if e.kind == "shared")
    return EnvironmentSpec(
        name=name, kind="mash-up", python=shared.python, entries=sorted(entries), python_version=shared.python_version
    )


async def mash_up_specs(database_service: DatabaseService) -> list[EnvironmentSpec]:
    """The mash-ups a run may use: those whose default version is ready or building (D7.3), as compositions."""
    environments_db = database_service.get_environments_db()
    specs = []
    for record in await environments_db.environments():
        if record.kind != "mash-up" or not record.entries:
            continue
        default = await environments_db.get_default(record.name)
        if default is not None and default.state in (VersionState.READY, VersionState.BUILDING):
            specs.append(_mash_up_spec(record.name, set(record.entries)))
    return specs


async def mash_up_spec(database_service: DatabaseService, name: str) -> EnvironmentSpec | None:
    """A mash-up the database holds, as a composition (an administrator makes its later versions, D7.7)."""
    records = await database_service.get_environments_db().environments()
    record = next((r for r in records if r.name == name and r.kind == "mash-up" and r.entries), None)
    return _mash_up_spec(record.name, set(record.entries or [])) if record is not None else None


def combines_entries(entries: set[str], manifest: Manifest) -> bool:
    """Whether ``entries`` combines separate ones: more than one is left once the libraries another of them `requires`
    are set aside. A component with the engines it needs is one; two components are two, whether or not they need the
    same engine."""
    needed = {required for entry in manifest.entries if entry.id in entries for required in entry.requires}
    engines = {entry.id for entry in manifest.entries if entry.kind == "library" and entry.id in needed}
    return len(entries - engines) > 1


async def _builds_under_way(database_service: DatabaseService) -> int:
    """The mash-up versions being locked or built here (D7.5's slots). Not a builder version's: its run locks and
    builds it on GitHub, and here its image is only pulled, so it holds no slot while its run goes on, for up to a
    day (docs/plan-builder-versions.md)."""
    environments_db = database_service.get_environments_db()
    count = 0
    for record in await environments_db.environments():
        if record.kind == "mash-up":
            versions = await environments_db.list_versions(record.name)
            count += sum(1 for v in versions if v.state in _UNDER_WAY and "builder" not in (v.spec or {}))
    return count


async def mash_up_version(
    database_service: DatabaseService,
    request: NewMashUpVersion,
    created_by: str,
    roles: frozenset[str],
    *,
    builder: bool = False,
) -> EnvironmentVersion:
    """A new version of the mash-up of exactly the entries ``request`` names, resolving: some entries moved as their
    flag allows (a commit on a branch of their own repository, for `updates: branches`). The version is always
    restricted to its maker (and the administrators), whatever the flag, because a mash-up with no default is given
    to the next run that needs its entries (``mash_up_for``) and this one is built from what the administrator gave.
    It is never made the default here. The mash-up is made with this version, so a request that is refused leaves
    nothing behind. The entries are those ``roles`` may use. `environment_service.VersionRequestError` when they
    cannot be composed, or a commit is refused; its lock and build are the caller's to start (``resolve_and_build``).

    A ``builder`` version (docs/plan-builder-versions.md) is the builder workflow's to lock and build on GitHub instead
    (``builder.start``): its moves need no flag, but a branch (B2); it holds a slot of its maker's
    ``user_versions_building_max`` (`TooManyBuildingError`) and none of this cluster's (``_builds_under_way``)."""
    spec, version_request = _mash_up_request(request, roles)
    return await environment_service.create_composed(
        database_service,
        spec,
        version_request,
        created_by,
        bundled=False,
        restrict_to_maker=True,
        builder=builder,
        building_cap=get_settings().user_versions_building_max if builder else None,
    )


def check_mash_up_version(request: NewMashUpVersion, roles: frozenset[str], *, builder: bool = False) -> str:
    """The name of the mash-up `mash_up_version` would make a version of, once ``request`` has passed every check it
    makes that asks no one: what a client may ask before its commit is pushed. Nothing is made. Only GitHub's answer
    (that each commit is on its branch of the entry's own repository) and the caller's count of versions being built
    are left to the request itself. `environment_service.VersionRequestError` says why it would be refused."""
    spec, version_request = _mash_up_request(request, roles)
    environment_service.check_composed(spec, version_request, bundled=False, builder=builder)
    return spec.name


def _mash_up_request(request: NewMashUpVersion, roles: frozenset[str]) -> tuple[EnvironmentSpec, NewEnvironmentVersion]:
    """The mash-up ``request`` names and the version it asks for, once its entries, those ``roles`` may use, can be
    composed."""
    entries = set(request.entries) | set(request.with_entries)
    problems = composable(entries, usable(load_manifest(), roles))
    if problems:
        raise environment_service.VersionRequestError("; ".join(problems))
    return _mash_up_spec(mash_up_name(entries), entries), NewEnvironmentVersion(
        entries=request.entries, note=request.note
    )


async def _run_version(database_service: DatabaseService, name: str) -> EnvironmentVersion | None:
    """The version of mash-up ``name`` a run is given: its default; else the newest of those a run may be given that is
    neither failed nor retired; else the newest of them, which says why none can be used. Those a run may be given are
    the unrestricted ones and the ones made for a run, never an administrator's own restricted version of the same
    entries (`mash_up_version`)."""
    environments_db = database_service.get_environments_db()
    default = await environments_db.get_default(name)
    if default is not None:
        return default
    candidates = [
        v
        for v in await environments_db.list_versions(name)
        if v.restricted_to is None or (v.spec or {}).get("made_for_run")
    ]
    ended = (VersionState.FAILED, VersionState.RETIRED)
    return next((v for v in candidates if v.state not in ended), next(iter(candidates), None))


async def mash_up_for(
    database_service: DatabaseService, entries: set[str], created_by: str
) -> tuple[EnvironmentVersion, SimulatorVersion | None]:
    """The version of the mash-up of exactly ``entries`` a run uses, made if it does not exist yet (D7.4): locked here,
    while the request waits, so a conflict is a 409 with pixi's explanation; its build is the caller's to start (the
    simulator returned, None when it is already under way or done). `MashUpError` when it cannot be made or used.

    The first version of a mash-up that combines separate entries (`combines_entries`) is **held**: restricted to its
    maker, marked `made_for_run`, and not made the default, so no run uses it (`versions.held`) until an environment
    administrator makes it the default (`PUT /registry/environments/{name}/default`). One entry with the engines it
    requires combines nothing: its mash-up is the default at once."""
    name = mash_up_name(entries)
    pairing = combines_entries(entries, load_manifest())
    environments_db = database_service.get_environments_db()
    # only a mash-up's first version is made for a run (D7.7): once it exists, runs are given it, or are told why they
    # cannot use it (`_run_version`)
    existing = await _run_version(database_service, name)
    if existing is not None:
        if existing.state in (VersionState.FAILED, VersionState.RETIRED):
            raise MashUpError(
                409,
                f"{existing.label} is {existing.state}: {existing.failure or 'see its page'}. An administrator"
                " can make a new version of it and make that the default",
            )
        return existing, None  # the same set is never built twice (D7.5)
    if await _builds_under_way(database_service) >= MAX_MASH_UP_BUILDS:
        raise MashUpError(429, f"{MAX_MASH_UP_BUILDS} environments are being made already; try again shortly")
    await environments_db.ensure_mash_up(name, sorted(entries))
    request = NewEnvironmentVersion(
        resolved_at=datetime.datetime.now(datetime.UTC), note=f"made for a run that needed {', '.join(sorted(entries))}"
    )
    try:
        version = await environment_service.create_composed(
            database_service,
            _mash_up_spec(name, entries),
            request,
            created_by,
            bundled=False,
            restrict_to_maker=pairing,
            made_for_run=True,
        )
    except environment_service.VersionRequestError as e:
        raise MashUpError(409, str(e)) from e
    except SourceCredentialsError as e:  # no version was recorded, so the next run tries again
        raise MashUpError(503, f"its private repositories cannot be read now: {e}") from e
    resolved = await resolve_made_for_run(database_service, version)
    if resolved is None:
        other = await _run_version(database_service, name)  # another request's, made at the same moment
        if other is not None and other.state not in (VersionState.FAILED, VersionState.RETIRED):
            return other, None
        failed = await environments_db.get_version(version.database_id)
        raise MashUpError(409, (failed.failure if failed else None) or f"{version.label} did not resolve")
    built, simulator = resolved
    if pairing:
        review = "; held until an administrator makes it the default"
    else:
        await environments_db.set_default(name, built.database_id)  # nothing combined: runs use it at once
        review = ""
    logger.info(f"{built.label} made for a run by {created_by}: {', '.join(sorted(entries))}{review}")
    return built, simulator
