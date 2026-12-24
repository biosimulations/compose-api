"""A composed version restricted to its creator is held to the rule a user version is
(docs/plan-environment-versions.md, "User versions"): only its creator, and the environment administrators, run it,
and no run is given it as the version of a mash-up. The prebuilt path (``create_version``) always kept it; the
composed path (``create_resolving``) dropped ``restricted_to``, and ``mash_up_for`` took the first version a mash-up
had, whoever it was restricted to."""

import itertools
import uuid
from collections.abc import Collection
from dataclasses import dataclass

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from compose_api.authorization import can_read, readable_clause
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.datasets_db import DatasetQuery
from compose_api.db.services.environments_db import VersionSource
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.db.tables.simulator_tables import ORMSimulation
from compose_api.environments import compliance_runs, lifecycle, pixi
from compose_api.observability.datasets import ORIGIN_MANIFEST, ArtifactRecord
from compose_api.simulation import builds
from compose_api.simulation.models import (
    EnvironmentVersion,
    JobType,
    SimulationRequest,
    VersionState,
    Visibility,
)
from compose_api.simulation.prebuilt import prebuilt_definition
from tests.environments.test_mash_up_creation import NEEDED, fresh  # noqa: F401
from tests.fixtures.mash_up_fixtures import Locks

CREATOR = "auth0|creator"
ANOTHER = "auth0|another"


def _source(restricted_to: str | None) -> VersionSource:
    return VersionSource(spec={"entries": []}, origin="registry", created_by=CREATOR, restricted_to=restricted_to)


@pytest.mark.asyncio
async def test_a_composed_version_made_for_its_creator_alone_is_stored_restricted_to_them(
    database_service: DatabaseServiceSQL,
) -> None:
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    mine = await environments_db.create_resolving(name, "mash-up", _source(CREATOR))
    everyones = await environments_db.create_resolving(name, "mash-up", _source(None))
    assert (mine.restricted_to, everyones.restricted_to) == (CREATOR, None)
    stored = await environments_db.get_by_number(name, mine.number)  # what a later request reads, not what was returned
    assert stored is not None and stored.restricted_to == CREATOR


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [ANOTHER, CREATOR], ids=["another user's run", "its creator's run"])
async def test_a_run_is_not_given_a_version_of_a_mash_up_that_is_restricted_to_someone(
    caller: str, database_service: DatabaseServiceSQL, locks: Locks, builds: list[str]
) -> None:
    """A run is given the default, or the first version a mash-up has: a restricted version is neither, for anyone (its
    creator names its number to run it). The version is restricted through the table, not through ``create_resolving``,
    so this holds whether or not the path that made it stored the restriction."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    first = await environments_db.create_resolving(name, "mash-up", _source(None))
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            update(ORMEnvironmentVersion)
            .where(ORMEnvironmentVersion.id == first.database_id)
            .values(restricted_to=CREATOR)
        )
    assert await environments_db.get_default(name) is None  # a run takes the first version a mash-up has
    given, simulator = await lifecycle.mash_up_for(database_service, NEEDED, caller)
    assert given.number == 2 and given.restricted_to == caller, f"{given.label} was made for this run"
    assert simulator is not None and given.state in (VersionState.BUILDING, VersionState.READY)
    # made for the run, but held until an administrator approves it
    assert await environments_db.get_default(name) is None
    kept = await environments_db.get_by_number(name, 1)
    assert kept is not None and kept.restricted_to == CREATOR  # the restricted version is left as it was
    assert len(locks.asked) == 1  # the run's own version was locked; the restricted one was not reused


@pytest.mark.asyncio
async def test_a_version_of_a_mash_up_that_is_everyones_is_still_used_by_a_run(
    database_service: DatabaseServiceSQL, locks: Locks, builds: list[str]
) -> None:
    """The same set is never built twice (D7.5): only a restricted version is passed over. A mash-up whose first
    version is under way (made by an administrator, no default yet) is what the next run is given."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    first = await environments_db.create_resolving(name, "mash-up", _source(None))
    given, started = await lifecycle.mash_up_for(database_service, NEEDED, ANOTHER)
    assert (given.number, started) == (first.number, None) and locks.asked == []


@dataclass(frozen=True)
class _Caller:
    subject: str
    roles: frozenset[str] = frozenset({"user"})


ENVIRONMENT_ADMIN = _Caller("auth0|ops", frozenset({"user", "env-admin"}))
#: reads every private run (``admin_role``), but not every version: an environment's are its administrators' to see
RUN_ADMIN = _Caller("auth0|reader", frozenset({"user", "run-admin"}))
ROLES = {"environment_admin_role": "env-admin", "admin_role": "run-admin"}


async def _with_cases(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch, restricted_to: str | None
) -> tuple[EnvironmentVersion, dict[int, str]]:
    """A ready composed version, of a mash-up of its own (its runs keep its versions), restricted to ``restricted_to``
    or everyone's, and the runs its compliance cases were submitted as, recorded and queued, not sent to SLURM."""
    from compose_api import dependencies

    for service in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(dependencies, service, lambda: None)
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name({"pbsim-common", uuid.uuid4().hex})
    await environments_db.ensure_mash_up(name, ["pbsim-common"])
    source = VersionSource(
        spec={"entries": [{"id": "pbsim-common"}]},  # an entry with cases
        origin="registry",
        created_by=CREATOR,
        restricted_to=restricted_to,
        runtime_contract=pixi.RUNTIME_CONTRACT,
    )
    version = await environments_db.create_resolving(name, "mash-up", source)
    image = f"ghcr.io/example/cases@sha256:{uuid.uuid4().hex * 2}"
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    assert await environments_db.set_resolved(version.database_id, simulator.database_id, "lock", "0" * 64) is None
    await environments_db.set_state(version.database_id, VersionState.READY)
    ready = await environments_db.get_version(version.database_id)
    assert ready is not None
    submitted = await compliance_runs.start(database_service, ready)
    runs = [r.simulation_id for r in await environments_db.compliance_runs(version.database_id) if r.simulation_id]
    assert submitted > 0 and len(runs) == submitted
    return ready, await _produced(database_service, runs)


async def _produced(database_service: DatabaseServiceSQL, runs: list[int]) -> dict[int, str]:
    """Each run given its SLURM job and a file it wrote, as a run that has started and written one has, so that
    each route that reads a run has something to answer with; the runs, each with its dataset's id."""
    datasets = database_service.get_datasets_db()
    produced = {}
    for run in runs:
        job = await database_service.get_hpc_db().insert_hpcrun(
            slurmjobid=8_000_000 + run, job_type=JobType.SIMULATION, ref_id=run, correlation_id=f"corr-cases-{run}"
        )
        await datasets.register(run, job.database_id, [ArtifactRecord(path="output/a.csv", origin=ORIGIN_MANIFEST)])
        found, _ = await datasets.page(DatasetQuery(simulation_id=run))
        produced[run] = found[0].id
    return produced


ROUTES = ("detail", "status", "listed", "dataset", "datasets listed")


def _everywhere(runs: Collection[int]) -> dict[str, set[int]]:
    return {route: set(runs) for route in ROUTES}


async def _seen(caller: _Caller | None, runs: dict[int, str]) -> dict[str, set[int]]:
    """The runs ``caller`` may read through each route that reads a run, its own or its datasets, one by one or
    listed: each route asks ``can_read`` of the run, or filters by ``readable_clause``."""
    from compose_api.api.main import app
    from compose_api.authorization import get_caller

    async def as_caller() -> _Caller | None:
        return caller

    app.dependency_overrides[get_caller] = as_caller
    try:
        seen: dict[str, set[int]] = {route: set() for route in ROUTES}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            for run, dataset in runs.items():
                for route, answer in (
                    ("detail", await client.get(f"/simulations/{run}")),
                    ("status", await client.get("/results/simulation/status", params={"simulation_id": run})),
                    ("dataset", await client.get(f"/datasets/{dataset}")),
                ):
                    assert answer.status_code in (200, 404), answer.text
                    if answer.status_code == 200:
                        seen[route].add(run)
            page = await client.get("/simulations", params={"limit": 1000})
            assert page.status_code == 200, page.text
            seen["listed"] = {s["simulation_id"] for s in page.json()["simulations"]} & set(runs)
            page = await client.get("/datasets", params={"limit": 1000})
            assert page.status_code == 200, page.text
            seen["datasets listed"] = {d["simulation_id"] for d in page.json()["datasets"]} & set(runs)
    finally:
        app.dependency_overrides.pop(get_caller, None)
    return seen


@pytest.mark.asyncio
async def test_a_restricted_versions_compliance_runs_are_seen_by_those_who_see_the_version(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runs of its cases, started by the service, are seen by exactly those who may see the version, its creator
    and the environment administrators, and by everyone once it is made the default (docs/plan-builder-versions.md,
    B6, B7): read as the version stands, so nothing is changed on the runs when it is."""
    version, runs = await _with_cases(database_service, monkeypatch, CREATOR)
    with override_settings(**ROLES):
        for caller in (None, _Caller(ANOTHER), RUN_ADMIN):
            assert await _seen(caller, runs) == _everywhere(())
        for caller in (_Caller(CREATOR), ENVIRONMENT_ADMIN):
            assert await _seen(caller, runs) == _everywhere(runs)
        await database_service.get_environments_db().set_default(version.environment, version.database_id)
        assert await _seen(None, runs) == _everywhere(runs)


@pytest.mark.asyncio
async def test_an_everyone_versions_compliance_runs_are_public_as_before(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, runs = await _with_cases(database_service, monkeypatch, None)
    with override_settings(**ROLES):
        assert await _seen(None, runs) == _everywhere(runs)


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", [Visibility.PRIVATE, Visibility.PUBLIC])
async def test_a_run_someone_submitted_in_a_restricted_version_keeps_its_own_rule(
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    simulation_request: SimulationRequest,
    visibility: Visibility,
) -> None:
    """Only the service's own runs follow the version: a run its creator submitted is read as its owner chose."""
    version, _ = await _with_cases(database_service, monkeypatch, CREATOR)
    assert version.simulator_id is not None
    simulator = await database_service.get_simulator_db().get_simulator(version.simulator_id)
    assert simulator is not None
    owned = await database_service.get_simulator_db().insert_simulation(
        sim_request=simulation_request,
        experiment_id=f"experiment-own-{uuid.uuid4().hex[:8]}",
        simulator_version=simulator,
        owner_sub=CREATOR,
        visibility=visibility,
        environment_version_id=version.database_id,
    )
    runs = await _produced(database_service, [owned.database_id])
    with override_settings(**ROLES):
        for reader in (_Caller(CREATOR), RUN_ADMIN):
            assert await _seen(reader, runs) == _everywhere(runs)
        others = runs if visibility == Visibility.PUBLIC else {}
        for caller in (None, _Caller(ANOTHER), ENVIRONMENT_ADMIN):
            assert await _seen(caller, runs) == _everywhere(others)


PRIVATE_REPOSITORY = "repo-role"
#: every kind of caller, the two administrator roles alone and together, with and without a private repository's role
CALLERS: dict[str, _Caller | None] = {
    "anonymous": None,
    "another user": _Caller(ANOTHER),
    "another user with the repository's role": _Caller(ANOTHER, frozenset({"user", PRIVATE_REPOSITORY})),
    "the creator": _Caller(CREATOR),
    "the creator with the repository's role": _Caller(CREATOR, frozenset({"user", PRIVATE_REPOSITORY})),
    "an environment administrator": ENVIRONMENT_ADMIN,
    "an environment administrator with the repository's role": _Caller(
        ENVIRONMENT_ADMIN.subject, ENVIRONMENT_ADMIN.roles | {PRIVATE_REPOSITORY}
    ),
    "a run administrator": RUN_ADMIN,
    "a run administrator with the repository's role": _Caller(
        RUN_ADMIN.subject, RUN_ADMIN.roles | {PRIVATE_REPOSITORY}
    ),
    "both administrators": _Caller("auth0|both", frozenset({"user", "env-admin", "run-admin"})),
}


@dataclass(frozen=True)
class _Run:
    owner: str | None
    visibility: Visibility
    roles: frozenset[str]
    version: str  # "restricted" (to CREATOR), "everyone's", or "none"


def _may_read(caller: _Caller | None, run: _Run, environment_admin_role: str, admin_role: str) -> bool:
    """The rule as decided, written apart from the code: a private repository's roles first; then a run the service
    started (no owner) in a version restricted to its creator, only by that creator or an environment administrator;
    then a public run by anyone, a private one by its owner or an `admin_role` holder."""
    roles = caller.roles if caller is not None else frozenset()
    if not run.roles <= roles:
        return False
    if run.owner is None and run.version == "restricted":
        environment_admin = bool(environment_admin_role) and environment_admin_role in roles
        if not (environment_admin or (caller is not None and caller.subject == CREATOR)):
            return False
    if run.visibility is Visibility.PUBLIC:
        return True
    if caller is None:
        return False
    return (bool(admin_role) and admin_role in roles) or (run.owner is not None and run.owner == caller.subject)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment_admin_role", "admin_role"),
    [("env-admin", "run-admin"), ("", "run-admin"), ("env-admin", ""), ("", "")],
)
async def test_one_by_one_and_listed_reads_follow_the_rule_for_every_run_and_caller(
    database_service: DatabaseServiceSQL,
    simulation_request: SimulationRequest,
    environment_admin_role: str,
    admin_role: str,
) -> None:
    """`can_read` and `readable_clause` against the rule (`_may_read`) for every kind of run: owned by nobody, the
    creator or another; public or private; in a private repository or not; in a restricted version, an everyone's one
    or none."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name({"pbsim-common", uuid.uuid4().hex})  # its own: its runs keep its versions
    await environments_db.ensure_mash_up(name, ["pbsim-common"])
    versions = {
        "restricted": await environments_db.create_resolving(name, "mash-up", _source(CREATOR)),
        "everyone's": await environments_db.create_resolving(name, "mash-up", _source(None)),
    }
    image = f"ghcr.io/example/rule@sha256:{uuid.uuid4().hex * 2}"
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    runs: dict[int, _Run] = {}
    for owner, visibility, roles, version in itertools.product(
        (None, CREATOR, ANOTHER),
        (Visibility.PUBLIC, Visibility.PRIVATE),
        (frozenset(), frozenset({PRIVATE_REPOSITORY})),
        ("restricted", "everyone's", "none"),
    ):
        inserted = await database_service.get_simulator_db().insert_simulation(
            sim_request=simulation_request,
            experiment_id=f"experiment-rule-{uuid.uuid4().hex[:10]}",
            simulator_version=simulator,
            owner_sub=owner,
            visibility=visibility,
            environment_version_id=versions[version].database_id if version in versions else None,
            access_roles=roles,
        )
        runs[inserted.database_id] = _Run(owner, visibility, roles, version)

    async def read(caller: _Caller | None) -> tuple[set[int], set[int]]:
        access = await database_service.get_simulator_db().get_simulations_access(list(runs))
        assert len(access) == len(runs)
        one_by_one = {a.simulation_id for a in access if can_read(caller, a)}
        async with database_service.async_sessionmaker() as session:
            query = select(ORMSimulation.id).where(ORMSimulation.id.in_(list(runs)), readable_clause(caller))
            listed = set((await session.execute(query)).scalars().all())
        return one_by_one, listed

    roles_set = {"environment_admin_role": environment_admin_role, "admin_role": admin_role}
    with override_settings(**roles_set):
        for label, caller in CALLERS.items():
            expected = {i for i, run in runs.items() if _may_read(caller, run, environment_admin_role, admin_role)}
            assert await read(caller) == (expected, expected), label
    await environments_db.set_default(name, versions["restricted"].database_id)  # everyone's now: its runs follow
    with override_settings(**roles_set):
        expected = {i for i, run in runs.items() if run.visibility is Visibility.PUBLIC and not run.roles}
        assert await read(None) == (expected, expected)
