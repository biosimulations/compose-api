"""A builder version's image is only ever pulled (docs/plan-builder-versions.md, B4a). If its pull fails it is not built
in this cluster, by either backend, nor is a build of it under way joined, and its version fails saying why. Nor is its
code run here otherwise: its image is not read back (reading imports its modules), on its build or on request, and its
uv form is not made (uv would build its entries). Asked of what is stored now, and of the image's definition, so a
second simulator of that definition, or another version naming that image, is held too. Any other image's failed pull
still falls back to a build, and any other version is read back and exported, as before. Against the real database;
the pull, the builds and the in-cluster Jobs are stood in for."""

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, cast

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from compose_api import dependencies
from compose_api.api.routers import registry as registry_router
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import VersionSource
from compose_api.db.tables.simulator_tables import ORMSimulator
from compose_api.environments import lifecycle, uv_export
from compose_api.environments import service as environment_service
from compose_api.simulation import build_k8s, builds, handlers
from compose_api.simulation.models import ContainerEngine, EnvironmentVersion, SimulatorVersion, VersionState
from compose_api.simulation.prebuilt import prebuilt_definition
from tests.api.test_builder_fetch import _dispatched, _resolving
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.simulation.test_environment_builds import _build_run, _NoDownload, mount  # noqa: F401

CREATOR = "auth0|creator"
RECORD = {"run_id": "13801234567", "html_url": "https://github.com/o/b/actions/runs/13801234567", "recipe": "FROM x\n"}
#: a pixi lock with one PyPI package, as `uv_export.pypi_pins` reads one
PIXI_LOCK = (
    "version: 6\npackages:\n- pypi: https://example.org/numpy-2.0.0-py3-none-any.whl\n  name: numpy\n  version: 2.0.0\n"
)


def _image() -> str:
    return f"ghcr.io/biosimulations/compose-builder@sha256:{uuid.uuid4().hex * 2}"


async def _version_of(
    database_service: DatabaseServiceSQL, simulator: SimulatorVersion, image: str, *, builder: bool
) -> EnvironmentVersion:
    """A version of ``simulator``, naming ``image``, in an environment of its own: a builder version (its run
    recorded), or an administrator's."""
    environments_db = database_service.get_environments_db()
    source = VersionSource(image=image, created_by=CREATOR, restricted_to=CREATOR if builder else None)
    name = f"pull-only-{uuid.uuid4().hex[:8]}"
    version, _ = await environments_db.create_version(name, "prebuilt", simulator.database_id, source)
    if builder:
        await environments_db.set_builder_run(version.database_id, RECORD)
    stored = await environments_db.get_version(version.database_id)
    assert stored is not None
    return stored


async def _held(
    database_service: DatabaseServiceSQL, *, builder: bool, image: str | None = None
) -> tuple[EnvironmentVersion, SimulatorVersion]:
    """A version naming ``image`` (a new one by default), and its simulator, as `simulator_for` finds or makes it."""
    image = image or _image()
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    return await _version_of(database_service, simulator, image, builder=builder), simulator


async def _twin(database_service: DatabaseServiceSQL, simulator: SimulatorVersion) -> SimulatorVersion:
    """A second simulator of ``simulator``'s definition: nothing makes a definition unique (`simulator_for` looks,
    then inserts), and the image on disk and the build locks are the definition's."""
    engine = ContainerEngine[simulator.container_def.containerization_engine.name]
    async with database_service.async_sessionmaker() as session, session.begin():
        twin = ORMSimulator(
            container_def=simulator.container_def.representation,
            container_def_hash=simulator.container_def_hash,
            container_engine=engine,
        )
        session.add(twin)
        await session.flush()
        twin_id = twin.id
    second = await database_service.get_simulator_db().get_simulator(twin_id)
    assert second is not None and second.database_id != simulator.database_id
    return second


@pytest.fixture
def builds_started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each build started, by backend: none completes."""
    started: list[str] = []

    def backend(name: str) -> Any:
        async def build(*args: object, **kwargs: object) -> None:
            started.append(name)
            raise RuntimeError(f"the {name} build failed")

        return build

    monkeypatch.setattr(handlers, "_build_container_and_wait", backend("slurm"))
    monkeypatch.setattr(build_k8s, "build_and_wait", backend("k8s"))
    return started


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Each read-back started, by reader and version: the in-cluster Jobs that run an image to read it, and the
    reading of what a build left; each reads something."""
    started: list[tuple[str, int]] = []

    def reader(name: str) -> Any:
        async def reads(database_service: object, version: EnvironmentVersion) -> bool:
            started.append((name, version.database_id))
            return True

        return reads

    for name in ("inspect_prebuilt_version", "inspect_shared_version", "record_contents"):
        monkeypatch.setattr(lifecycle, name, reader(name))
    return started


async def _fetch(database_service: DatabaseServiceSQL, simulator: SimulatorVersion) -> None:
    """Fetch the simulator's image whose pull fails; a build joined would wait for ever, so it times out instead."""
    fetch = handlers._download_or_build_container(
        cast(Any, _NoDownload()),
        simulator,
        database_service.get_hpc_db(),
        cast(Any, None),
        "r",
        simulator_db=database_service.get_simulator_db(),
        environments_db=database_service.get_environments_db(),
    )
    await asyncio.wait_for(fetch, timeout=10)


@pytest.mark.asyncio
@pytest.mark.usefixtures("mount")
@pytest.mark.parametrize("backend", ["k8s", "slurm"])
@pytest.mark.parametrize("under_way", [False, True])
async def test_a_builder_versions_image_that_cannot_be_pulled_is_never_built(
    database_service: DatabaseServiceSQL, builds_started: list[str], backend: str, under_way: bool
) -> None:
    _, simulator = await _held(database_service, builder=True)
    if under_way:  # a build another process started (before this rule, say) is not joined either
        await _build_run(database_service, simulator, "RUNNING")
    with override_settings(build_backend=backend), pytest.raises(handlers.PullOnlyError, match="only pulled"):
        await _fetch(database_service, simulator)
    assert builds_started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("mount")
@pytest.mark.parametrize("builders", ["first", "second"])
async def test_a_simulator_of_a_builder_versions_definition_is_never_built_whichever_it_holds(
    database_service: DatabaseServiceSQL, builds_started: list[str], builders: str
) -> None:
    """Two simulators of one definition: whichever a builder version holds, the other's image, the same one, is not
    built here either."""
    image = _image()
    first = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    second = await _twin(database_service, first)
    held, fetched = (first, second) if builders == "first" else (second, first)
    await _version_of(database_service, held, image, builder=True)
    await _version_of(database_service, fetched, image, builder=False)
    with override_settings(build_backend="k8s"), pytest.raises(handlers.PullOnlyError, match="only pulled"):
        await _fetch(database_service, fetched)
    assert builds_started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("mount")
@pytest.mark.parametrize("backend", ["k8s", "slurm"])
async def test_any_other_image_that_cannot_be_pulled_is_built_as_before(
    database_service: DatabaseServiceSQL, builds_started: list[str], backend: str
) -> None:
    await _held(database_service, builder=True)  # a builder version of another image holds that image alone
    _, simulator = await _held(database_service, builder=False)
    with override_settings(build_backend=backend), pytest.raises(RuntimeError, match=f"the {backend} build failed"):
        await _fetch(database_service, simulator)
    assert builds_started == [backend]


@pytest.mark.asyncio
@pytest.mark.usefixtures("mount", "builds_started")
async def test_a_builder_version_whose_image_cannot_be_pulled_fails_saying_why(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    version, simulator = await _held(database_service, builder=True)
    monkeypatch.setattr(dependencies, "get_required_simulation_service", lambda: _NoDownload())
    monkeypatch.setattr(dependencies, "get_required_job_monitor", lambda: object())
    await lifecycle.build_version(version, simulator)
    failed = await database_service.get_environments_db().get_version(version.database_id)
    assert failed is not None and failed.state == VersionState.FAILED
    assert failed.failure == "its image could not be pulled, and a builder version's image is never built here"


class _Pulled:
    """A pull that succeeds, leaving nothing on disk: image tracking is off here, so the pull is recorded as is."""

    async def download_container(self, image: object) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("builder", [True, False])
async def test_a_builder_versions_image_is_not_read_back_when_pulled(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch, read: list[tuple[str, int]], builder: bool
) -> None:
    """Reading back a pulled image runs a Job that imports its modules: its builder's code, in this cluster. A builder
    version's read-back is its run's; any other version's image is read back as before."""
    version, simulator = await _held(database_service, builder=builder)

    async def no_cases(version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(lifecycle, "start_compliance", no_cases)
    monkeypatch.setattr(dependencies, "get_required_simulation_service", lambda: _Pulled())
    monkeypatch.setattr(dependencies, "get_required_job_monitor", lambda: object())
    with override_settings(build_backend="k8s"):
        await lifecycle.build_version(version, simulator)
    ready = await database_service.get_environments_db().get_version(version.database_id)
    assert ready is not None and ready.state == VersionState.READY
    assert read == ([] if builder else [("inspect_prebuilt_version", version.database_id)])


@pytest.mark.asyncio
@pytest.mark.parametrize("reread", [False, True])
async def test_an_image_a_builder_version_holds_is_not_read_back_for_any_version(
    database_service: DatabaseServiceSQL, read: list[tuple[str, int]], reread: bool
) -> None:
    """Asked of what is stored now: a builder version read before its run was recorded, an administrator's version
    naming a builder version's image, and one read before it was given that image's simulator, are not read back
    either."""
    environments_db = database_service.get_environments_db()
    stale = await _resolving(database_service)  # as it was read before its dispatch
    await environments_db.set_builder_run(stale.database_id, RECORD)
    builders, simulator = await _held(database_service, builder=True)
    assert builders.image is not None
    sharing, _ = await _held(database_service, builder=False, image=builders.image)
    unresolved = await _resolving(database_service)  # as it was read before it was resolved
    assert (
        await environments_db.set_resolved(unresolved.database_id, simulator.database_id, PIXI_LOCK, "0" * 64) is None
    )
    with override_settings(build_backend="k8s"):
        for version in (stale, builders, sharing, unresolved):
            await lifecycle.read_back(version, reread=reread)
        assert read == []
        other, _ = await _held(database_service, builder=False)
        await lifecycle.read_back(other, reread=reread)
    assert read == [("inspect_prebuilt_version", other.database_id)]


@dataclass(frozen=True)
class _Admin:
    subject: str = "auth0|ops"
    roles: frozenset[str] = frozenset({"user", "env-admin"})


@pytest.mark.asyncio
async def test_an_administrator_is_refused_reading_back_a_builder_version_here(
    database_service: DatabaseServiceSQL, read: list[tuple[str, int]]
) -> None:
    """The route that reads a version's image again answers 409 for a builder version, and for any version holding a
    builder version's image, rather than start nothing; another version of the same mash-up is read again as
    before."""
    from compose_api.authorization import get_caller

    async def admin() -> _Admin:
        return _Admin()

    app = FastAPI()
    app.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    app.dependency_overrides[get_caller] = admin
    environments_db = database_service.get_environments_db()
    dispatched = await _dispatched(database_service)
    _, simulator = await _held(database_service, builder=True)
    sharing = await _resolving(database_service)  # an administrator's version given a builder version's image
    resolved = await environments_db.set_resolved(sharing.database_id, simulator.database_id, PIXI_LOCK, "0" * 64)
    assert resolved is None
    other = await _resolving(database_service)
    for version in (dispatched, sharing, other):  # past the route's own 409 for an image not built yet
        await environments_db.set_state(version.database_id, VersionState.READY)
    base = f"/registry/environments/{dispatched.environment}/versions"
    with override_settings(environment_admin_role="env-admin", build_backend="k8s"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            for version in (dispatched, sharing):
                refused = await client.post(f"{base}/{version.number}/inspect")
                assert refused.status_code == 409, refused.text
                detail = f"{version.label}'s image is a builder version's: only that version's run reads it back"
                assert refused.json()["detail"] == detail
            assert read == []
            again = await client.post(f"{base}/{other.number}/inspect")
            assert again.status_code == 202, again.text
    assert read == [("inspect_shared_version", other.database_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched", [True, False])
async def test_a_builder_versions_uv_form_is_not_made_here(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch, dispatched: bool
) -> None:
    """uv locks a version's entries in a Job here, building those it must to read their metadata: a builder version's
    entries are its creator's commits, so its uv form is its run's. The version is the one read before its dispatch,
    as `build_and_export` is given it."""
    locked: list[str] = []

    async def uv_lock(project: str, pixi_image: str, suffix: str, sources: object = ()) -> str:
        locked.append(project)
        return 'version = 1\n\n[[package]]\nname = "numpy"\nversion = "2.0.0"\n'

    monkeypatch.setattr(build_k8s, "uv_lock", uv_lock)
    monkeypatch.setattr(uv_export, "needs_conda", lambda spec: False)
    environments_db = database_service.get_environments_db()
    version = await _resolving(database_service)
    if dispatched:
        await environments_db.set_builder_run(version.database_id, RECORD)
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(_image()))
    assert await environments_db.set_resolved(version.database_id, simulator.database_id, PIXI_LOCK, "0" * 64) is None
    kept = await environment_service.export_uv(database_service, version, "s")
    assert (kept, len(locked)) == ((False, 0) if dispatched else (True, 1))
