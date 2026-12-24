"""Mash-ups made for a run (docs/plan-environment-composition.md, step 7b-3; D7.3 to D7.7): a run whose classes no
environment covers gets the mash-up of exactly their entries, locked while the request waits, built in the background,
used again by the next run that needs the same set; only a signed-in caller causes one, two at a time."""

import asyncio
import datetime
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, FastAPI
from sqlalchemy import delete, select, update

from compose_api.api.main import app as api_app
from compose_api.api.routers import registry as registry_router
from compose_api.authentication import DEFAULT_ROLE, AuthenticatedPrincipal, get_optional_principal
from compose_api.authorization import get_caller
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import VersionSource
from compose_api.db.tables.environment_tables import ORMComplianceRun, ORMEnvironment, ORMEnvironmentVersion
from compose_api.db.tables.simulator_tables import ORMSimulation
from compose_api.environments import compliance, compliance_runs, lifecycle, pixi
from compose_api.environments import service as environment_service
from compose_api.environments.versions import VersionUnavailableError, version_for
from compose_api.registry.environments import EnvironmentSpec, load_environments
from compose_api.registry.manifest import CurationLevel, load_manifest
from compose_api.registry.resolver import covering_environment, needed_entries
from compose_api.simulation import handlers
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr
from compose_api.simulation.models import NewEnvironmentVersion, SimulationFileType, VersionState
from tests.fixtures.mash_up_fixtures import Locks

COPASI = "local:pbsim_common.simulators.copasi_process.CopasiUTCStep"
DOSE = "local:viva_basic_processes.intervention.Intervention"
NEEDED = {"libvcell", "pbsim-common", "python-copasi", "pyvcell", "tellurium", "viva-basic-processes"}
USER = AuthenticatedPrincipal(
    subject="auth0|someone", issuer="https://t/", audience=("a",), scopes=frozenset(), permissions=frozenset(),
    roles=frozenset({DEFAULT_ROLE}),
)  # fmt: skip


SINGLE = {"viva-basic-processes"}  # an entry no declared environment holds: its mash-up is it alone

# one component with the engine it requires, none of them in a declared environment, by the address of a class of each
WITH_ENGINE = {
    "local:viva_copasi.processes.CopasiUTCStep": {"viva-copasi", "python-copasi"},
    "local:viva_tellurium.processes.TelluriumUTCStep": {"viva-tellurium", "tellurium"},
    "local:viva_smoldyn.processes.SmoldynProcess": {"viva-smoldyn", "smoldyn-vcell"},
}


async def _drop(database_service: DatabaseServiceSQL, name: str) -> None:
    """The mash-up ``name`` and its versions, if there is one; runs that used them no longer say which."""
    async with database_service.async_sessionmaker() as session, session.begin():
        env = (await session.execute(select(ORMEnvironment).where(ORMEnvironment.name == name))).scalar_one_or_none()
        if env is None:
            return
        versions = select(ORMEnvironmentVersion.id).where(ORMEnvironmentVersion.environment_id == env.id)
        await session.execute(
            update(ORMSimulation)
            .where(ORMSimulation.environment_version_id.in_(versions))
            .values(environment_version_id=None)
        )
        await session.execute(update(ORMEnvironment).where(ORMEnvironment.id == env.id).values(default_version_id=None))
        await session.execute(delete(ORMEnvironmentVersion).where(ORMEnvironmentVersion.environment_id == env.id))
        await session.execute(delete(ORMEnvironment).where(ORMEnvironment.id == env.id))


@pytest_asyncio.fixture(autouse=True)
async def fresh(database_service: DatabaseServiceSQL) -> None:
    """These tests' documents all need the same entries, so the same mash-up: none of it is left from another test.
    Imported by the other modules that make that mash-up."""
    await _drop(database_service, lifecycle.mash_up_name(NEEDED))


@pytest_asyncio.fixture(autouse=True)
async def alone(database_service: DatabaseServiceSQL, fresh: None) -> None:
    """This module's other mash-ups are made anew too, and none another test left holds a build slot or is taken up
    again."""
    for entries in [SINGLE, *WITH_ENGINE.values()]:
        await _drop(database_service, lifecycle.mash_up_name(entries))
    environments_db = database_service.get_environments_db()
    for record in await environments_db.environments():
        if record.kind == "mash-up":
            for version in await environments_db.list_versions(record.name):
                await environments_db.set_state(version.database_id, VersionState.RETIRED)


@pytest.fixture
def signed_in() -> Iterator[FastAPI]:
    async def principal() -> AuthenticatedPrincipal:
        return USER

    api_app.dependency_overrides[get_optional_principal] = principal
    yield api_app
    api_app.dependency_overrides.pop(get_optional_principal, None)


def _document(tmp_path: Path, *addresses: str) -> tuple[str, bytes, str]:
    state = {f"p{i}": {"_type": "process", "address": a} for i, a in enumerate(addresses)}
    return ("doc.pbg", json.dumps({"state": state}).encode(), "application/json")


async def _submit(client: httpx.AsyncClient, tmp_path: Path, *addresses: str, **params: str | int) -> httpx.Response:
    files = {"uploaded_file": _document(tmp_path, *addresses)}
    return await client.post("/simulation/run", params=params, files=files)


async def _builds_started() -> None:
    """Wait for the builds a refused run started in tasks of their own."""
    await asyncio.gather(*lifecycle._resumed)


def test_a_mash_up_is_named_by_its_entries_and_only_composable_ones_qualify() -> None:
    manifest = load_manifest()
    assert needed_entries([COPASI[6:], DOSE[6:]], manifest) == NEEDED
    name = lifecycle.mash_up_name(NEEDED)
    assert name == lifecycle.mash_up_name(set(NEEDED)) and len(name) == len("mash-") + 10
    assert lifecycle.composable(NEEDED, manifest) == []
    (catalog_only,) = lifecycle.composable({"viva-amici"}, manifest)  # a catalog wrapper: no install, `listed`
    assert "does not say how it installs" in catalog_only
    # an entry that installs but is only `listed` is refused: checked on a copy of the manifest, so the rule is tested
    # whichever entries happen to be `listed` today
    downgraded = manifest.model_copy(
        update={
            "entries": [
                e.model_copy(update={"level": CurationLevel.LISTED}) if e.id == "viva-tellurium" else e
                for e in manifest.entries
            ]
        }
    )
    (listed,) = lifecycle.composable({"viva-tellurium"}, downgraded)
    assert "a mash-up needs `tested`" in listed
    # the framework groups onboarded at `tested` compose, with their `requires`
    groups = {"viva-copasi", "viva-tellurium", "viva-cobra", "viva-maboss", "viva-nfsim", "viva-smoldyn"}
    assert lifecycle.composable(manifest.with_requirements(groups), manifest) == []
    # viva-pde-particle is composable since composition 7c-4: its classes may join a mash-up
    assert lifecycle.composable(manifest.with_requirements({"viva-pde-particle"}), manifest) == []


def test_declared_environments_cover_before_mash_ups() -> None:
    manifest = load_manifest()
    environments = load_environments()
    shared = next(e for e in environments.environments if e.kind == "shared")
    wide = EnvironmentSpec(name="mash-wide", kind="mash-up", python=shared.python, entries=sorted(shared.entries))
    assert covering_environment({"pbsim-common"}, manifest, environments, mash_ups=[wide]) is shared
    both = EnvironmentSpec(name="mash-both", kind="mash-up", python=shared.python, entries=sorted(NEEDED))
    assert covering_environment(NEEDED, manifest, environments, mash_ups=[wide, both]) is both
    assert covering_environment(NEEDED, manifest, environments) is None


@pytest.mark.asyncio
async def test_a_run_no_environment_covers_gets_a_mash_up_made_for_it(
    signed_in: FastAPI, database_service: DatabaseServiceSQL, locks: Locks, builds: list[str], tmp_path: Path
) -> None:
    """A new pairing is made, locked and built for the run that needs it, over HTTP, but that run is refused until an
    administrator approves it."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        first = await _submit(client, tmp_path, COPASI, DOSE)
        assert first.status_code == 409 and "must approve" in first.json()["detail"]
        name = lifecycle.mash_up_name(NEEDED)
        assert len(locks.asked) == 1  # locked in the request
        await _builds_started()
        assert builds == [f"{name}@1"]  # built, though the request failed
        environments_db = database_service.get_environments_db()
        assert await environments_db.get_default(name) is None  # never the default until reviewed
        made_for_run = next(v for v in await environments_db.list_versions(name) if (v.spec or {}).get("made_for_run"))
        assert made_for_run.state == VersionState.BUILDING and made_for_run.created_by == USER.subject
        assert made_for_run.restricted_to == USER.subject  # runnable by no one else until promoted
        assert '"viva-basic-processes" = { "git"' in (made_for_run.spec or {})["pixi_toml"]
        record = next(r for r in await environments_db.environments() if r.name == name)
        assert (record.kind, record.entries) == ("mash-up", sorted(NEEDED))

        again = await _submit(client, tmp_path, COPASI, DOSE)  # the same set: the same mash-up, not built again
        assert again.status_code == 409 and "must approve" in again.json()["detail"]
        await _builds_started()
        assert len(locks.asked) == 1 and builds == [f"{name}@1"]

        covered = await _submit(client, tmp_path, COPASI)  # registry_env covers it, as before
        assert not (covered.status_code == 400 and "violations" in covered.text), covered.text
        assert len(locks.asked) == 1


@pytest.mark.asyncio
async def test_a_core_short_name_does_not_stop_a_mash_up_being_inferred(
    database_service: DatabaseServiceSQL, locks: Locks, builds: list[str], tmp_path: Path
) -> None:
    """`local:RAMEmitter`, the engine's default emitter and a short name the core entry accepts, counts as that core
    class: it used to be "unregistered", so a run that used it fell back to registry_env and was refused there."""
    from fastapi import HTTPException

    from compose_api.api.routers import simulation as simulation_router

    path = tmp_path / "doc.pbg"
    path.write_bytes(_document(tmp_path, COPASI, DOSE, "local:RAMEmitter")[1])
    tasks = BackgroundTasks()
    name = lifecycle.mash_up_name(NEEDED)
    with pytest.raises(HTTPException) as refused:  # reached the mash-up path (and its review gate), not registry_env
        await simulation_router._inferred(path, SimulationFileType.PBG, USER, tasks)
    assert refused.value.status_code == 409 and name in str(refused.value.detail)
    await _builds_started()


@pytest.mark.asyncio
async def test_nothing_is_made_for_an_anonymous_caller_or_a_run_validation_refuses(
    http_api_client: httpx.AsyncClient, signed_in: FastAPI, locks: Locks, builds: list[str], tmp_path: Path
) -> None:
    api_app.dependency_overrides.pop(get_optional_principal, None)  # anonymous, through the real dependency
    anonymous = await _submit(http_api_client, tmp_path, COPASI, DOSE)
    assert anonymous.status_code == 401 and "sign in" in anonymous.json()["detail"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        signed_in.dependency_overrides[get_optional_principal] = lambda: USER
        unsafe = await _submit(client, tmp_path, COPASI, DOSE, "local:!os.system")
        unregistered = await _submit(client, tmp_path, COPASI, DOSE, "local:numpy.Solver")
    assert unsafe.status_code == 400 and unregistered.status_code == 400
    assert locks.asked == [] and builds == []


@pytest.mark.asyncio
async def test_entries_that_conflict_are_a_409_with_pixis_explanation(
    signed_in: FastAPI, database_service: DatabaseServiceSQL, locks: Locks, builds: list[str], tmp_path: Path
) -> None:
    locks.refuse = "Because pbsim-common depends on numpy<2 and viva-basic-processes on numpy>=2"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        refused = await _submit(client, tmp_path, COPASI, DOSE)
        again = await _submit(client, tmp_path, COPASI, DOSE)  # its failed first version answers, not a new lock
    assert refused.status_code == 409 and "numpy" in refused.json()["detail"]
    assert again.status_code == 409 and len(locks.asked) == 1 and builds == []


@pytest.mark.asyncio
async def test_at_most_two_mash_ups_are_made_at_a_time(
    database_service: DatabaseServiceSQL, locks: Locks, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def busy(_: Any) -> int:
        return lifecycle.MAX_MASH_UP_BUILDS

    monkeypatch.setattr(lifecycle, "_builds_under_way", busy)
    with pytest.raises(lifecycle.MashUpError) as refused:
        await lifecycle.mash_up_for(database_service, {"pbsim-common", "viva-basic-processes"}, USER.subject)
    assert refused.value.status == 429 and locks.asked == []


@pytest.mark.asyncio
async def test_an_administrator_makes_a_mash_ups_later_versions(
    database_service: DatabaseServiceSQL, locks: Locks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7.7: only the first version is made for a run; after that (here: after a conflict), an administrator."""
    from compose_api import dependencies
    from compose_api.api.routers import registry as registry_router
    from compose_api.authorization import get_caller
    from compose_api.config import override_settings

    locks.refuse = "a conflict"
    with pytest.raises(lifecycle.MashUpError):
        await lifecycle.mash_up_for(database_service, NEEDED, USER.subject)
    locks.refuse = None
    for service in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(dependencies, service, lambda: None)
    built: list[str] = []

    async def build(version: Any, simulator: Any) -> None:
        built.append(version.label)

    monkeypatch.setattr(lifecycle, "build_version", build)

    async def no_uv(*_: Any) -> bool:
        return False

    monkeypatch.setattr(environment_service, "export_uv", no_uv)
    admin = FastAPI()
    admin.include_router(registry_router.config.router, prefix=registry_router.config.prefix)

    @dataclass(frozen=True)
    class Admin:
        subject: str = "auth0|ops"
        roles: frozenset[str] = frozenset({"user", "env-admin"})

    async def caller() -> Admin:
        return Admin()

    admin.dependency_overrides[get_caller] = caller
    name = lifecycle.mash_up_name(NEEDED)
    with override_settings(environment_admin_role="env-admin"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin), base_url="http://t") as client:
            created = await client.post(f"/registry/environments/{name}/versions", json={"note": "again"})
    assert created.status_code == 201, created.text
    assert created.json()["number"] == 2 and built == [f"{name}@2"]
    assert created.json()["restricted_to"] == "auth0|ops"  # held like the first, until an administrator promotes it


@dataclass(frozen=True)
class _Admin:
    subject: str = "auth0|ops"
    roles: frozenset[str] = field(default_factory=lambda: frozenset({"user", "env-admin"}))


async def _made_for_run_version(
    database_service: DatabaseServiceSQL,
    name: str,
    *,
    created_by: str = USER.subject,
    state: VersionState = VersionState.READY,
    made_for_run: bool = True,
) -> int:
    """A mash-up's version restricted to its maker, as `mash_up_for` leaves a held one (or, without
    ``made_for_run``, as an administrator's own), in ``state``: its id."""
    environments_db = database_service.get_environments_db()
    async with database_service.async_sessionmaker() as session, session.begin():
        existing = (
            await session.execute(select(ORMEnvironment).where(ORMEnvironment.name == name))
        ).scalar_one_or_none()
        if existing is None:
            session.add(ORMEnvironment(name=name, kind="mash-up", entries=sorted(NEEDED)))
    spec: dict[str, Any] = {"entries": [{"id": e} for e in sorted(NEEDED)]}
    if made_for_run:
        spec["made_for_run"] = True
    source = VersionSource(
        spec=spec, origin="registry", runtime_contract=pixi.RUNTIME_CONTRACT, restricted_to=created_by
    )
    version = await environments_db.create_resolving(name, "mash-up", source)
    definition = ContainerizationFileRepr(
        representation=f"Bootstrap: docker\nFrom: example/{name}:{version.database_id}\n",
        containerization_engine=ContainerizationEngine.APPTAINER,
    )
    simulator = await database_service.get_simulator_db().insert_simulator(definition)
    await environments_db.set_resolved(version.database_id, simulator.database_id, "lock", uuid.uuid4().hex * 2)
    if state != VersionState.BUILDING:
        await environments_db.set_state(version.database_id, state)
    return version.database_id


@pytest.mark.asyncio
async def test_an_administrators_unpromoted_remake_is_not_given_to_an_ordinary_run(
    signed_in: FastAPI,
    database_service: DatabaseServiceSQL,
    locks: Locks,
    submits: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D7.7: an administrator's later version of a mash-up is held the same way as its first, until they promote it
    (`PUT …/default`). A run that needs the same entries keeps being refused for the held first version, never given
    the administrator's own unpromoted one."""
    name = lifecycle.mash_up_name(NEEDED)
    held_id = await _made_for_run_version(database_service, name)
    environments_db = database_service.get_environments_db()

    async def no_build(version: Any, simulator: Any) -> None:
        return None

    monkeypatch.setattr(lifecycle, "build_version", no_build)

    async def no_uv(*_: Any) -> bool:
        return False

    monkeypatch.setattr(environment_service, "export_uv", no_uv)
    admin = FastAPI()
    admin.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    admin.dependency_overrides[get_caller] = lambda: _Admin()
    with override_settings(environment_admin_role="env-admin"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=admin), base_url="http://t") as client:
            remade = await client.post(f"/registry/environments/{name}/versions", json={"note": "again"})
    assert remade.status_code == 201, remade.text
    assert remade.json()["number"] == 2 and remade.json()["restricted_to"] == _Admin().subject
    assert await environments_db.get_default(name) is None

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        refused = await _submit(client, tmp_path, COPASI, DOSE)
    assert refused.status_code == 409, refused.text
    assert "administrator must approve" in refused.text

    with pytest.raises(VersionUnavailableError, match="no default"):
        await version_for(database_service, None, None, name)
    unchanged = await environments_db.get_version(held_id)
    assert unchanged is not None and unchanged.state == VersionState.READY  # the held version itself, untouched


@pytest.mark.asyncio
async def test_an_administrator_approves_a_made_for_run_mash_up_through_the_existing_default_route(
    database_service: DatabaseServiceSQL,
) -> None:
    """A held version is approved through `PUT /registry/environments/{name}/default`, the route and the `ready` gate
    that promote any other restricted version."""
    name = f"mash-{uuid.uuid4().hex[:10]}"
    version_id = await _made_for_run_version(database_service, name)
    environments_db = database_service.get_environments_db()
    assert await environments_db.get_default(name) is None
    with pytest.raises(VersionUnavailableError, match="no default"):
        await version_for(database_service, None, None, name)

    app = FastAPI()
    app.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    app.dependency_overrides[get_caller] = lambda: _Admin()
    with override_settings(environment_admin_role="env-admin"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            approved = await client.put(f"/registry/environments/{name}/default", json={"number": 1})
    assert approved.status_code == 200, approved.text

    default = await environments_db.get_default(name)
    assert default is not None and default.database_id == version_id and default.restricted_to is None
    version, _ = await version_for(database_service, None, None, name)  # now usable, as any promoted version is
    assert version.database_id == version_id


ADMIN = AuthenticatedPrincipal(
    subject="auth0|ops", issuer="https://t/", audience=("a",), scopes=frozenset(), permissions=frozenset(),
    roles=frozenset({DEFAULT_ROLE, "env-admin"}),
)  # fmt: skip


@pytest.fixture
def submits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A submission reaches its record without a cluster: the services it asks for are stand-ins never called."""
    from compose_api import dependencies
    from compose_api.api.routers import simulation as simulation_router

    for name in ("get_simulation_service", "get_job_monitor"):
        monkeypatch.setattr(simulation_router, name, lambda: object())
    for name in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(dependencies, name, lambda: object())


@pytest.mark.asyncio
async def test_a_held_version_runs_for_administrators_alone_until_approved(
    signed_in: FastAPI, database_service: DatabaseServiceSQL, submits: None, tmp_path: Path
) -> None:
    """Naming the held version does not get its maker past the hold, and naming no version says why it cannot run."""
    name = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, name)
    named: dict[str, str | int] = {"environment": name, "environment_version": 1}
    with override_settings(environment_admin_role="env-admin"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
            maker = await _submit(client, tmp_path, COPASI, DOSE, **named)
            assert maker.status_code == 400, maker.text
            assert "awaits an environment administrator's approval" in maker.json()["detail"]
            unversioned = await _submit(client, tmp_path, COPASI, DOSE, environment=name)
            assert unversioned.status_code == 400 and "no default version" in unversioned.json()["detail"]

            signed_in.dependency_overrides[get_optional_principal] = lambda: ADMIN
            admin = await _submit(client, tmp_path, COPASI, DOSE, **named)
            assert admin.status_code == 200, admin.text

            environments_db = database_service.get_environments_db()
            version = await environments_db.get_by_number(name, 1)
            assert version is not None
            await environments_db.set_default(name, version.database_id)  # approved
            signed_in.dependency_overrides[get_optional_principal] = lambda: USER
            approved = await _submit(client, tmp_path, COPASI, DOSE, **named)
            assert approved.status_code == 200, approved.text


@pytest.mark.asyncio
async def test_a_restricted_version_not_made_for_a_run_is_still_its_makers_to_run(
    signed_in: FastAPI, database_service: DatabaseServiceSQL, submits: None, tmp_path: Path
) -> None:
    name = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, name, made_for_run=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        own = await _submit(client, tmp_path, COPASI, DOSE, environment=name, environment_version=1)
    assert own.status_code == 200, own.text


@pytest.mark.asyncio
async def test_a_held_versions_compliance_cases_run_in_it(database_service: DatabaseServiceSQL, submits: None) -> None:
    name = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, name)
    version = await database_service.get_environments_db().get_by_number(name, 1)
    assert version is not None
    assert await compliance_runs.start(database_service, version) > 0


@pytest.mark.asyncio
async def test_a_held_build_a_restart_cut_short_is_started_again(
    database_service: DatabaseServiceSQL, builds: list[str]
) -> None:
    """The watch builds it (at startup, then periodically): no run would, since none may use it."""
    name = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, name, state=VersionState.BUILDING)
    admins_own = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, admins_own, state=VersionState.BUILDING, made_for_run=False)

    await lifecycle.watch_builder_versions(database_service)
    await _builds_started()

    assert f"{name}@1" in builds and f"{admins_own}@1" not in builds


@pytest.mark.asyncio
async def test_time_alone_never_approves_a_held_version(database_service: DatabaseServiceSQL) -> None:
    name = f"mash-{uuid.uuid4().hex[:10]}"
    version_id = await _made_for_run_version(database_service, name)
    long_ago = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=365)
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id).values(created_at=long_ago)
        )

    await lifecycle.watch_builder_versions(database_service)

    assert await database_service.get_environments_db().get_default(name) is None


def _cases() -> set[tuple[str, str]]:
    return {(entry, case.name) for entry in NEEDED for case in compliance.load_cases(entry)}


async def _recorded(database_service: DatabaseServiceSQL, version_id: int) -> dict[tuple[str, str], int | None]:
    runs = await database_service.get_environments_db().compliance_runs(version_id)
    return {(run.entry, run.case): run.simulation_id for run in runs}


@pytest.mark.asyncio
async def test_a_refused_runs_mash_up_is_built_and_its_compliance_cases_run(
    signed_in: FastAPI,
    database_service: DatabaseServiceSQL,
    locks: Locks,
    submits: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """From the 409 to the cases an administrator reads: only the image, its read-back and its uv form are stand-ins."""

    async def done(*_: Any, **__: Any) -> None:
        return None

    async def no_uv(*_: Any) -> bool:
        return False

    monkeypatch.setattr(handlers, "ensure_image", done)
    monkeypatch.setattr(lifecycle, "read_back", done)
    monkeypatch.setattr(environment_service, "export_uv", no_uv)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        refused = await _submit(client, tmp_path, COPASI, DOSE)
    assert refused.status_code == 409, refused.text
    await _builds_started()

    version = await database_service.get_environments_db().get_by_number(lifecycle.mash_up_name(NEEDED), 1)
    assert version is not None and version.state == VersionState.READY
    assert _cases() and set(await _recorded(database_service, version.database_id)) == _cases()


@pytest.mark.asyncio
async def test_a_single_entrys_mash_up_is_the_default_at_once_and_built_after_the_response(
    signed_in: FastAPI,
    database_service: DatabaseServiceSQL,
    locks: Locks,
    builds: list[str],
    submits: None,
    tmp_path: Path,
) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        accepted = await _submit(client, tmp_path, DOSE)
    assert accepted.status_code == 200, accepted.text
    name = lifecycle.mash_up_name(SINGLE)
    default = await database_service.get_environments_db().get_default(name)
    assert default is not None and default.number == 1
    assert builds == [f"{name}@1"]


@pytest.mark.asyncio
async def test_only_an_administrator_retires_a_held_version(database_service: DatabaseServiceSQL) -> None:
    name = f"mash-{uuid.uuid4().hex[:10]}"
    await _made_for_run_version(database_service, name)
    app = FastAPI()
    app.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    retire = f"/registry/environments/{name}/versions/1/retire"
    with override_settings(environment_admin_role="env-admin"):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            app.dependency_overrides[get_caller] = lambda: _Admin(subject=USER.subject, roles=frozenset({"user"}))
            maker = await client.post(retire)
            assert maker.status_code == 403, maker.text
            app.dependency_overrides[get_caller] = lambda: _Admin()
            admin = await client.post(retire)
            assert admin.status_code == 200, admin.text


def _one_lock(monkeypatch: pytest.MonkeyPatch, gate: Any = None) -> None:
    """The lock Job, giving every request the same lock; ``gate`` is awaited first."""
    from compose_api.simulation import build_k8s

    text = f"version: 7\n# {uuid.uuid4().hex}\n"

    async def lock(*_: Any, **__: Any) -> str:
        if gate is not None:
            await gate()
        return text

    monkeypatch.setattr(build_k8s, "lock_composed", lock)


@pytest.mark.asyncio
async def test_an_administrator_can_make_a_retired_held_versions_lock_again(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _one_lock(monkeypatch)
    name = lifecycle.mash_up_name(NEEDED)
    first, _ = await lifecycle.mash_up_for(database_service, NEEDED, USER.subject)
    await database_service.get_environments_db().set_state(first.database_id, VersionState.RETIRED)

    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=1)
    again = await environment_service.create_composed(
        database_service,
        lifecycle._mash_up_spec(name, NEEDED),
        NewEnvironmentVersion(resolved_at=later),
        "auth0|ops",
        bundled=False,
        restrict_to_maker=True,
    )
    resolved = await environment_service.resolve_composed(database_service, again, "abcdef1")

    stored = await database_service.get_environments_db().get_version(again.database_id)
    assert resolved is not None and stored is not None and stored.failure is None


@pytest.mark.asyncio
async def test_two_first_runs_at_once_are_both_given_the_usable_version(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both find no mash-up and make one; the second to lock finds the first's lock and fails, and is given it."""
    both = asyncio.Barrier(2)

    async def none_under_way(_: Any) -> int:
        await both.wait()
        return 0

    monkeypatch.setattr(lifecycle, "_builds_under_way", none_under_way)
    second_locking, first_done = asyncio.Event(), asyncio.Event()
    asked: list[int] = []

    async def gate() -> None:
        asked.append(1)
        if len(asked) == 1:
            await second_locking.wait()
        else:
            second_locking.set()
            await first_done.wait()

    _one_lock(monkeypatch, gate)
    runs = [asyncio.create_task(lifecycle.mash_up_for(database_service, NEEDED, USER.subject)) for _ in range(2)]
    await asyncio.wait(runs, return_when=asyncio.FIRST_COMPLETED)
    first_done.set()
    given = [version for version, _ in await asyncio.gather(*runs)]
    later, _ = await lifecycle.mash_up_for(database_service, NEEDED, USER.subject)

    assert len({v.database_id for v in [*given, later]}) == 1
    assert later.state == VersionState.BUILDING


@pytest.mark.asyncio
async def test_a_lock_a_restart_cut_short_is_taken_up_again(
    database_service: DatabaseServiceSQL, builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def restart() -> None:
        raise asyncio.CancelledError

    _one_lock(monkeypatch, restart)
    with pytest.raises(asyncio.CancelledError):
        await lifecycle.mash_up_for(database_service, NEEDED, USER.subject)
    name = lifecycle.mash_up_name(NEEDED)
    environments_db = database_service.get_environments_db()
    (stuck,) = await environments_db.list_versions(name)
    assert stuck.state == VersionState.RESOLVING

    _one_lock(monkeypatch)
    await lifecycle.watch_builder_versions(database_service)
    await _builds_started()

    version = await environments_db.get_version(stuck.database_id)
    assert version is not None and version.state == VersionState.BUILDING
    assert f"{name}@1" in builds and await environments_db.get_default(name) is None


@pytest.mark.asyncio
async def test_compliance_a_restart_cut_short_is_started_again_for_the_cases_with_no_run(
    database_service: DatabaseServiceSQL, submits: None
) -> None:
    never, partly = f"mash-{uuid.uuid4().hex[:10]}", f"mash-{uuid.uuid4().hex[:10]}"
    never_id = await _made_for_run_version(database_service, never)
    partly_id = await _made_for_run_version(database_service, partly)
    approved = f"mash-{uuid.uuid4().hex[:10]}"
    approved_id = await _made_for_run_version(database_service, approved)
    await database_service.get_environments_db().set_default(approved, approved_id)
    version = await database_service.get_environments_db().get_by_number(partly, 1)
    assert version is not None
    await compliance_runs.start(database_service, version)
    kept, lost = sorted(_cases())[0], sorted(_cases())[1:]
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            delete(ORMComplianceRun).where(
                ORMComplianceRun.environment_version_id == partly_id, ORMComplianceRun.entry != kept[0]
            )
        )
    before = await _recorded(database_service, partly_id)
    assert lost and set(before) < _cases()

    await lifecycle.watch_builder_versions(database_service)

    assert set(await _recorded(database_service, never_id)) == _cases()
    assert set(await _recorded(database_service, approved_id)) == _cases()
    after = await _recorded(database_service, partly_id)
    assert set(after) == _cases()
    assert {case: after[case] for case in before} == before  # what had a run keeps it


@pytest.mark.asyncio
async def test_a_single_entrys_build_a_restart_cut_short_is_taken_up_again(
    database_service: DatabaseServiceSQL, builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is the default at once, so not held; left `building` it would keep one of the build slots."""
    _one_lock(monkeypatch)
    version, _ = await lifecycle.mash_up_for(database_service, SINGLE, USER.subject)
    assert version.restricted_to is None and not builds

    await lifecycle.watch_builder_versions(database_service)
    await _builds_started()

    assert builds == [f"{lifecycle.mash_up_name(SINGLE)}@1"]


@pytest.mark.parametrize("address", WITH_ENGINE)
@pytest.mark.asyncio
async def test_a_component_with_the_engine_it_requires_runs_without_approval(
    signed_in: FastAPI,
    database_service: DatabaseServiceSQL,
    locks: Locks,
    builds: list[str],
    submits: None,
    tmp_path: Path,
    address: str,
) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        accepted = await _submit(client, tmp_path, address)
    assert accepted.status_code == 200, accepted.text
    name = lifecycle.mash_up_name(WITH_ENGINE[address])
    default = await database_service.get_environments_db().get_default(name)
    assert default is not None and default.number == 1 and default.restricted_to is None
    assert builds == [f"{name}@1"]


@pytest.mark.asyncio
async def test_two_components_that_share_an_engine_are_held(
    signed_in: FastAPI,
    database_service: DatabaseServiceSQL,
    locks: Locks,
    builds: list[str],
    submits: None,
    tmp_path: Path,
) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=signed_in), base_url="http://t") as client:
        refused = await _submit(client, tmp_path, COPASI, "local:viva_copasi.processes.CopasiUTCStep")
    assert refused.status_code == 409, refused.text
    await _builds_started()
    entries = load_manifest().with_requirements({"viva-copasi", "pbsim-common"})
    name = lifecycle.mash_up_name(entries)
    version = await database_service.get_environments_db().get_by_number(name, 1)
    assert version is not None and version.restricted_to == USER.subject
    assert await database_service.get_environments_db().get_default(name) is None


@pytest.mark.parametrize(
    ("named", "combined"),
    [
        (["viva-copasi"], False),
        (["pbsim-common"], False),  # four engines
        (["viva-pde-particle"], False),  # an engine that requires engines
        (["viva-copasi", "viva-tellurium"], True),
        (["viva-smoldyn", "viva-pde-particle"], True),  # both require smoldyn-vcell
        (["viva-multicell-blueprint-sim"], True),  # it requires other components
        (["python-copasi", "tellurium"], True),  # engines nothing else here requires
    ],
)
def test_only_separate_entries_are_a_combination(named: list[str], combined: bool) -> None:
    manifest = load_manifest()
    assert lifecycle.combines_entries(manifest.with_requirements(set(named)), manifest) is combined
