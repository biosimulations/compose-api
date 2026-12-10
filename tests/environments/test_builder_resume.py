"""A version's build ends it once, and a builder version a restart left `building` is pulled again
(docs/plan-builder-versions.md, step 2). Of two builds of one version at once, one makes it `ready` (the first to
succeed, even after the other failed), and only that one reads it back and starts its compliance cases; a version
retired meanwhile stays so. A builder version whose pull no process here is making (its pull cut short by a restart)
is pulled again by the watch; one this process is pulling is not, and one another process is pulling is waited for.
Against the real app and database; the pull, the cluster's services and the compliance runs are stood in for."""

import asyncio
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import update

from compose_api import dependencies
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import builder, lifecycle
from compose_api.environments.source_credentials import SourceCredentialsError
from compose_api.simulation import handlers, images
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from tests.api.test_authentication import app_with_test_auth0  # noqa: F401
from tests.api.test_builder_failure import LATE, _made_ago
from tests.api.test_builder_fetch import _dispatched
from tests.api.test_builder_report import _report, _token
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import FakeGitHubActions
from tests.simulation.test_builder_pull_only import _held

#: a run no other builder version of this module's database records (`_held`'s versions all record one run)
OWN_RUN = "13801239999"


class _Pulls:
    """The cluster's pull: each image asked for, recorded; each pull waits until ``open`` is set (set by default)."""

    def __init__(self) -> None:
        self.images: list[object] = []
        self.open = asyncio.Event()
        self.open.set()
        self.started = asyncio.Event()

    async def download_container(self, image: object) -> None:
        self.images.append(image)
        self.started.set()
        await self.open.wait()


@pytest_asyncio.fixture(autouse=True)
async def nothing_building(database_service: DatabaseServiceSQL) -> None:
    """No version an earlier test of this module left `building` (the database is the module's): each test pulls only
    what it makes."""
    async with database_service.async_sessionmaker() as session, session.begin():
        building = ORMEnvironmentVersion.state == VersionState.BUILDING.value
        await session.execute(update(ORMEnvironmentVersion).where(building).values(state=VersionState.FAILED.value))


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> _Pulls:
    pulls = _Pulls()
    monkeypatch.setattr(dependencies, "get_required_simulation_service", lambda: pulls)
    monkeypatch.setattr(dependencies, "get_required_job_monitor", lambda: object())
    return pulls


@pytest.fixture
def compliance(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Each version whose compliance cases were started, by id: none runs."""
    started: list[int] = []

    async def start(version: EnvironmentVersion) -> None:
        started.append(version.database_id)

    monkeypatch.setattr(lifecycle, "start_compliance", start)
    return started


async def _state(database_service: DatabaseServiceSQL, version: EnvironmentVersion) -> tuple[VersionState, str | None]:
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None
    return stored.state, stored.failure


# --- a build ends its version once -----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("cluster")
@pytest.mark.parametrize("builder", [True, False])
async def test_two_builds_of_one_version_at_once_end_it_once(
    database_service: DatabaseServiceSQL, compliance: list[int], read: list[tuple[str, int]], builder: bool
) -> None:
    """A version asked for again while building (an administrator's), or a builder version's pull resumed: it is made
    `ready`, read back (not a builder's) and its compliance started, once."""
    version, simulator = await _held(database_service, builder=builder)
    with override_settings(build_backend="k8s"):
        await asyncio.gather(*(lifecycle.build_version(version, simulator) for _ in range(2)))
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert compliance == [version.database_id]
    assert read == ([] if builder else [("inspect_prebuilt_version", version.database_id)])


@pytest.mark.asyncio
@pytest.mark.usefixtures("cluster")
async def test_a_version_retired_when_its_image_comes_is_left_as_it_is(
    database_service: DatabaseServiceSQL, compliance: list[int]
) -> None:
    version, simulator = await _held(database_service, builder=True)
    await database_service.get_environments_db().set_state(version.database_id, VersionState.RETIRED)
    await lifecycle.build_version(version, simulator)
    assert await _state(database_service, version) == (VersionState.RETIRED, None)
    assert compliance == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("cluster")
@pytest.mark.parametrize(
    ("builder_version", "raised", "failure"),
    [
        (
            True,
            handlers.PullOnlyError("the pull failed"),
            (
                "its image could not be pulled, and a builder version's image is never built here (a builder "
                "repository's package must be public: an administrator makes it public once, after its first run)"
            ),
        ),
        (False, RuntimeError("the build failed"), None),
    ],
)
async def test_a_build_that_succeeds_after_another_of_it_failed_makes_it_ready(
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    compliance: list[int],
    read: list[tuple[str, int]],
    builder_version: bool,
    raised: Exception,
    failure: str | None,
) -> None:
    """A version asked for again while building, or a builder version's pull resumed, whose other build failed first:
    its image came after all, so it is `ready`, its failure cleared, read back (not a builder's) and its compliance
    started, once. Only a build fails a version once it is building."""
    version, simulator = await _held(database_service, builder=builder_version)
    ensure_image = handlers.ensure_image

    async def fails(*_args: object, **_kwargs: object) -> None:
        raise raised

    monkeypatch.setattr(handlers, "ensure_image", fails)
    with override_settings(build_backend="k8s"):
        await lifecycle.build_version(version, simulator)
        state, failed = await _state(database_service, version)
        assert state == VersionState.FAILED and (failure is None or failed == failure)
        monkeypatch.setattr(handlers, "ensure_image", ensure_image)
        await lifecycle.build_version(version, simulator)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert compliance == [version.database_id]
    assert read == ([] if builder_version else [("inspect_prebuilt_version", version.database_id)])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raised",
    [
        handlers.PullOnlyError("the pull failed"),
        SourceCredentialsError("no token for its private repositories"),
        RuntimeError("the build failed"),
    ],
)
@pytest.mark.parametrize("meanwhile", [VersionState.READY, VersionState.RETIRED])  # another build of it ended first
async def test_a_version_no_longer_building_when_its_build_fails_is_left_as_it_is(
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    compliance: list[int],
    raised: Exception,
    meanwhile: VersionState,
) -> None:
    """Each way a build fails: its pull (a builder version's), its private repositories, anything else."""
    version, simulator = await _held(database_service, builder=True)
    await database_service.get_environments_db().set_state(version.database_id, meanwhile)

    async def fails(*_args: object, **_kwargs: object) -> None:
        raise raised

    monkeypatch.setattr(handlers, "ensure_image", fails)
    monkeypatch.setattr(dependencies, "get_required_simulation_service", lambda: object())
    monkeypatch.setattr(dependencies, "get_required_job_monitor", lambda: object())
    await lifecycle.build_version(version, simulator)
    assert await _state(database_service, version) == (meanwhile, None)
    assert compliance == []


# --- a builder version's pull, resumed -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_builder_version_a_restart_left_building_is_pulled_again(
    database_service: DatabaseServiceSQL, cluster: _Pulls, compliance: list[int]
) -> None:
    """Its run reported and the service stopped before the pull ended: nothing here is pulling it."""
    version, _ = await _held(database_service, builder=True)
    started = await lifecycle.resume_builder_pulls(database_service)
    assert len(started) == 1
    await asyncio.wait_for(asyncio.gather(*started), timeout=10)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert (len(cluster.images), compliance) == (1, [version.database_id])


@pytest.mark.asyncio
async def test_a_builder_version_this_process_is_pulling_is_not_pulled_again(
    database_service: DatabaseServiceSQL, cluster: _Pulls, compliance: list[int]
) -> None:
    version, simulator = await _held(database_service, builder=True)
    cluster.open.clear()
    pulling = asyncio.create_task(lifecycle.pull_builder_version(version, simulator))
    await asyncio.wait_for(cluster.started.wait(), timeout=10)
    assert await lifecycle.resume_builder_pulls(database_service) == []
    # the report's pull asked again returns at once: a second pull here would wait for the first's lock
    await asyncio.wait_for(lifecycle.pull_builder_version(version, simulator), timeout=5)
    cluster.open.set()
    await asyncio.wait_for(pulling, timeout=10)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert (len(cluster.images), compliance) == (1, [version.database_id])


@pytest.mark.asyncio
async def test_a_builder_version_another_process_is_pulling_is_waited_for(
    database_service: DatabaseServiceSQL, cluster: _Pulls, compliance: list[int]
) -> None:
    """Another API process pulling its image holds the image's lock, in the database: the pull resumed here waits
    for it, finds the image that process recorded, and pulls nothing; the version is made `ready` once."""
    version, simulator = await _held(database_service, builder=True)
    simulator_db = database_service.get_simulator_db()
    held, release = asyncio.Event(), asyncio.Event()

    async def elsewhere() -> None:
        async with simulator_db.container_lock(simulator.container_def_hash):
            held.set()
            await release.wait()
            await images.record_sif(simulator_db, simulator)  # its pull's record, in the shared database

    other = asyncio.create_task(elsewhere())
    await asyncio.wait_for(held.wait(), timeout=10)
    started = await lifecycle.resume_builder_pulls(database_service)
    assert len(started) == 1
    await asyncio.sleep(1)
    assert (cluster.images, started[0].done()) == ([], False)
    assert await _state(database_service, version) == (VersionState.BUILDING, None)
    release.set()
    await asyncio.wait_for(asyncio.gather(other, *started), timeout=20)
    assert cluster.images == []
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert compliance == [version.database_id]


@pytest.mark.asyncio
async def test_a_pull_cut_short_here_is_pulled_again(
    database_service: DatabaseServiceSQL, cluster: _Pulls, compliance: list[int]
) -> None:
    """A pull this process started and lost (its task cancelled) does not keep its version from being pulled again."""
    version, simulator = await _held(database_service, builder=True)
    cluster.open.clear()
    pulling = asyncio.create_task(lifecycle.pull_builder_version(version, simulator))
    await asyncio.wait_for(cluster.started.wait(), timeout=10)
    pulling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pulling
    assert await _state(database_service, version) == (VersionState.BUILDING, None)
    cluster.open.set()
    started = await lifecycle.resume_builder_pulls(database_service)
    await asyncio.wait_for(asyncio.gather(*started), timeout=10)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert (len(started), compliance) == (1, [version.database_id])


@pytest.mark.asyncio
async def test_only_builder_versions_left_building_are_pulled_again(
    database_service: DatabaseServiceSQL, cluster: _Pulls, compliance: list[int]
) -> None:
    """Not an administrator's version building (its pull is asked for again by asking for it), nor a builder version
    awaiting its run, or ready, or failed."""
    environments_db = database_service.get_environments_db()
    building, _ = await _held(database_service, builder=True)
    await _held(database_service, builder=False)
    await _dispatched(database_service)
    for state in (VersionState.READY, VersionState.FAILED):
        done, _ = await _held(database_service, builder=True)
        await environments_db.set_state(done.database_id, state)
    started = await lifecycle.resume_builder_pulls(database_service)
    await asyncio.wait_for(asyncio.gather(*started), timeout=10)
    assert (len(started), compliance) == (1, [building.database_id])


@pytest.mark.asyncio
@pytest.mark.usefixtures("cluster")
async def test_a_watch_pass_pulls_again_what_a_restart_left_building(
    database_service: DatabaseServiceSQL, compliance: list[int]
) -> None:
    """The watch's pass (`watch_builder_versions`, at startup and then periodically) also fails a version awaiting a
    run past its deadline: with no builder repository configured too, as a builder turned off may leave versions
    building and awaiting."""
    version, _ = await _held(database_service, builder=True)
    late = await _dispatched(database_service, run_id=OWN_RUN)
    await _made_ago(database_service, late, 24 * 3600 + 60)
    await lifecycle.watch_builder_versions(database_service)
    await asyncio.wait_for(asyncio.gather(*lifecycle._resumed), timeout=10)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert await _state(database_service, late) == (VersionState.FAILED, LATE)
    assert compliance == [version.database_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("cluster")
async def test_a_failing_run_watch_does_not_keep_a_pull_from_being_resumed(
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    compliance: list[int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    version, _ = await _held(database_service, builder=True)

    async def fails(_database_service: object) -> None:
        raise RuntimeError("GitHub could not be asked")

    monkeypatch.setattr(builder, "watch_runs", fails)
    await lifecycle.watch_builder_versions(database_service)
    await asyncio.wait_for(asyncio.gather(*lifecycle._resumed), timeout=10)
    assert await _state(database_service, version) == (VersionState.READY, None)
    assert compliance == [version.database_id]
    assert "Watching the builder versions: fails failed" in caplog.text


@pytest.mark.asyncio
async def test_a_failing_resume_does_not_keep_a_late_version_from_failing(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    late = await _dispatched(database_service, run_id=OWN_RUN)
    await _made_ago(database_service, late, 24 * 3600 + 60)

    async def fails(_database_service: object) -> list[asyncio.Task[None]]:
        raise RuntimeError("the database could not be read")

    monkeypatch.setattr(lifecycle, "resume_builder_pulls", fails)
    await lifecycle.watch_builder_versions(database_service)
    assert await _state(database_service, late) == (VersionState.FAILED, LATE)
    assert "Watching the builder versions: fails failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_the_pull_a_report_starts_is_not_started_again_by_the_watch(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watch pass while the pull the report started is under way here starts no second pull of the version."""
    version = await _dispatched(database_service, run_id=OWN_RUN)
    during: list[list[Any]] = []

    async def pull(pulled: EnvironmentVersion, simulator: SimulatorVersion) -> None:
        during.append(await lifecycle.resume_builder_pulls(database_service))

    monkeypatch.setattr(lifecycle, "build_version", pull)
    headers = _token(github_actions, run_id=OWN_RUN)
    taken = await http_api_client.post("/builder/report", headers=headers, json=_report())
    assert taken.status_code == 202, taken.text
    assert during == [[]]
    assert await _state(database_service, version) == (VersionState.BUILDING, None)
