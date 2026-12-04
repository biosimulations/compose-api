"""User versions (docs/plan-environment-versions.md, "User versions"): a builder (`environment_builder_role`) who is
not an environment administrator registers an image their workspace's CI built, as a version they alone run, until an
administrator makes it the default; and with no `environment_builder_role` named, the service answers exactly as before.

The proof is real (compose_api/environments/provenance.py against uv's attested image and viva-biogears' attested and
unattested ones, served from the captures in tests/fixtures/resources/provenance/, with the trust root sigstore-python
ships). viva-biogears' own image of a branch's commit goes the whole path as environments.yaml declares it; tests that
need an image no one has registered yet point a copy of its `user_builds` at uv's repository. The
image's pull is the run path's own function, replaced as tests/environments/test_version_routes.py replaces it."""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncGenerator, Iterator

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from compose_api.api.routers import compute as compute_router
from compose_api.api.routers import registry as registry_router
from compose_api.api.routers import results as results_router
from compose_api.api.routers import simulation as simulation_router
from compose_api.api.routers import simulations as simulations_router
from compose_api.authentication import get_optional_principal
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import EnvironmentsORMExecutor, TooManyBuildingError, VersionSource
from compose_api.environments import provenance, service
from compose_api.environments.versions import VersionUnavailableError, chosen_for, resolve_versions, version_for
from compose_api.registry.environments import load_environments
from compose_api.simulation import handlers
from compose_api.simulation.builds import simulator_for
from compose_api.simulation.models import EnvironmentVersion, JobType, VersionState
from compose_api.simulation.prebuilt import prebuilt_definition
from tests.environments.test_provenance import (
    BIOGEARS_ATTESTED_IMAGE,
    BIOGEARS_IMAGE,
    BIOGEARS_PROVENANCE,
    UV,
    UV_IMAGE,
    UV_INDEX,
    UV_PROVENANCE,
    Served,
    biogears_served,
    bundled_trust_root,
    uv_served,
)
from tests.environments.test_version_routes import ADMIN, ROLE, Builds, FakeCaller, _as
from tests.fixtures.builder_fixtures import WHOLE

ENVIRONMENT = "viva-biogears"  # declares user builds (environments.yaml)
PREBUILT = "viva-pde-particle"  # declares none
BUILDER_ROLE = "env-builder"
CREATOR = FakeCaller("auth0|creator", frozenset({"user", BUILDER_ROLE}))
OTHER = FakeCaller("auth0|other", frozenset({"user", BUILDER_ROLE}))
UNVETTED = FakeCaller("auth0|unvetted")  # signed in, without the builder role


def _builder() -> FakeCaller:
    """A new caller holding the builder role."""
    return FakeCaller(f"auth0|{uuid.uuid4().hex}", frozenset({"user", BUILDER_ROLE}))


VERSIONS = f"/registry/environments/{ENVIRONMENT}/versions"


def _digest(repository: str = "ghcr.io/example/pde") -> str:
    return f"{repository}@sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}"


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> Iterator[Builds]:
    """The image's pull, replaced; environment administration configured."""
    from compose_api import dependencies

    fake = Builds()
    monkeypatch.setattr(handlers, "ensure_image", fake)
    for name in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(registry_router, name, lambda: None)
        monkeypatch.setattr(dependencies, name, lambda: None)
    with override_settings(environment_admin_role=ROLE):
        yield fake


@pytest.fixture
def allowed() -> Iterator[None]:
    """The service allows user versions: it names a builder role (`environment_builder_role`)."""
    with override_settings(environment_builder_role=BUILDER_ROLE):
        yield


@pytest_asyncio.fixture
async def app(database_service: DatabaseServiceSQL) -> AsyncGenerator[FastAPI]:
    app = FastAPI()
    for router in (registry_router, simulations_router, simulation_router, compute_router, results_router):
        app.include_router(router.config.router, prefix=router.config.prefix)
    yield app


def _signed_in(app: FastAPI, caller: FakeCaller | None) -> httpx.AsyncClient:
    """``_as``, for the routes that read the principal itself too (a run's submission)."""

    async def principal() -> FakeCaller | None:
        return caller

    app.dependency_overrides[get_optional_principal] = principal
    return _as(app, caller)


@pytest.fixture(autouse=True)
def trust_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sigstore's trust root as sigstore-python ships it, instead of the one its TUF repository serves today."""
    monkeypatch.setattr(provenance, "_verifier_of", lambda day: bundled_trust_root())


def _serve(monkeypatch: pytest.MonkeyPatch, served: Served) -> Served:
    monkeypatch.setattr(provenance, "transport", httpx.MockTransport(served.handle))
    return served


@pytest.fixture
def uv_builds(monkeypatch: pytest.MonkeyPatch) -> Served:
    """viva-biogears' user builds are uv's repository, workflow and image; GitHub and ghcr.io answer as captured."""
    current = load_environments()
    environments = [
        e.model_copy(update={"user_builds": UV}) if e.name == ENVIRONMENT else e for e in current.environments
    ]
    patched = current.model_copy(update={"environments": environments})
    monkeypatch.setattr(service, "load_environments", lambda: patched)
    return _serve(monkeypatch, uv_served())


@pytest.fixture
def uv_environment(monkeypatch: pytest.MonkeyPatch) -> tuple[str, Served]:
    """A new environment for each test, declared as viva-biogears is but with uv's user builds, so no one has a version
    of uv's image in it yet: its name, and GitHub and ghcr.io answering as captured."""
    current = load_environments()
    biogears = next(e for e in current.environments if e.name == ENVIRONMENT)
    name = f"user-builds-{uuid.uuid4().hex[:8]}"
    fresh = biogears.model_copy(update={"name": name, "user_builds": UV})
    patched = current.model_copy(update={"environments": [*current.environments, fresh]})
    monkeypatch.setattr(service, "load_environments", lambda: patched)
    return name, _serve(monkeypatch, uv_served())


def _held_counts(monkeypatch: pytest.MonkeyPatch, together: int) -> list[int]:
    """Each count of a caller's building versions, once taken (for real), is held until ``together`` have been taken or
    a moment has passed: requests at the same moment then overlap as far as they can, so a missing lock shows. The
    counts, in order."""
    count = EnvironmentsORMExecutor._building_for
    counted: list[int] = []
    everyone = asyncio.Event()

    async def held(session: AsyncSession, subject: str) -> int:
        building = await count(session, subject)
        counted.append(building)
        if len(counted) >= together:
            everyone.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(everyone.wait(), 0.3)
        return building

    monkeypatch.setattr(EnvironmentsORMExecutor, "_building_for", staticmethod(held))
    return counted


def _stale_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count taken before GitHub is asked, as a request of the same caller's at the same moment leaves it: none
    building yet."""

    async def none_yet(self: EnvironmentsORMExecutor, subject: str) -> int:
        return 0

    monkeypatch.setattr(EnvironmentsORMExecutor, "building_for", none_yet)


async def _restricted(
    database_service: DatabaseServiceSQL,
    environment: str,
    creator: FakeCaller | None,
    state: VersionState,
    image: str | None = None,
) -> EnvironmentVersion:
    """A user version of ``creator``'s (None: a version everyone's), recorded directly: what the route records once an
    image is proven."""
    image = image or _digest()
    simulator = await simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    environments_db = database_service.get_environments_db()
    subject = creator.subject if creator is not None else None
    source = VersionSource(image=image, created_by=subject or ADMIN.subject, restricted_to=subject)
    version, _ = await environments_db.create_version(environment, "prebuilt", simulator.database_id, source)
    await environments_db.set_state(version.database_id, state)
    return version


@pytest.mark.asyncio
async def test_with_user_versions_off_only_an_administrator_makes_a_version(
    app: FastAPI, builds: Builds, uv_builds: Served
) -> None:
    """The switch off: answered exactly as before user versions, and GitHub is never asked. Who asks is answered
    before what they sent is read, as an administrator's route answers: a body the request model refuses is still a 401
    or a 403."""
    bogus = {"image": UV_IMAGE, "bogus": 1}  # NewEnvironmentVersion forbids other fields
    with override_settings(environment_builder_role=""):  # as deployed until a release turns it on
        async with _as(app, None) as anonymous:
            assert (await anonymous.post(VERSIONS, json={"image": UV_IMAGE})).status_code == 401
            assert (await anonymous.post(VERSIONS, json=bogus)).status_code == 401
        async with _as(app, CREATOR) as creator:
            refused = await creator.post(VERSIONS, json={"image": UV_IMAGE})
            assert refused.status_code == 403 and "administrator role" in refused.json()["detail"]
            assert (await creator.post(VERSIONS, json=bogus)).status_code == 403
        async with _as(app, ADMIN) as admin:  # control: the body is read once the caller may ask
            assert (await admin.post(VERSIONS, json=bogus)).status_code == 422
    assert uv_builds.asked == [] and builds.started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_only_an_environment_that_declares_user_builds_takes_user_versions(
    app: FastAPI, builds: Builds, uv_builds: Served
) -> None:
    async with _as(app, CREATOR) as creator:
        refused = await creator.post(f"/registry/environments/{PREBUILT}/versions", json={"image": _digest()})
        assert refused.status_code == 403 and "administrator role" in refused.json()["detail"]
        bogus = await creator.post(f"/registry/environments/{PREBUILT}/versions", json={"bogus": 1})
        assert bogus.status_code == 403
        composed = await creator.post("/registry/environments/registry_env/versions", json={})
        assert composed.status_code == 403
        assert (await creator.post(VERSIONS, json={"bogus": 1})).status_code == 422  # control: here they may ask
    async with _as(app, None) as anonymous:
        unsigned = await anonymous.post(VERSIONS, json={"image": UV_IMAGE})
        assert unsigned.status_code == 401 and "sign in" in unsigned.json()["detail"]
        assert (await anonymous.post(VERSIONS, json={"bogus": 1})).status_code == 401
    assert uv_builds.asked == [] and builds.started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_being_signed_in_is_not_enough_a_user_version_needs_the_builder_role(
    app: FastAPI, builds: Builds, uv_builds: Served
) -> None:
    """docs/plan-builder-versions.md B1: an administrator vets the people who may run their own code. A signed-in caller
    without the role is refused before their request is read, and GitHub is never asked; with it, the same request
    is read."""
    async with _as(app, UNVETTED) as unvetted:
        refused = await unvetted.post(VERSIONS, json={"image": UV_IMAGE})
        assert refused.status_code == 403 and "builder role" in refused.json()["detail"]
        assert (await unvetted.post(VERSIONS, json={"bogus": 1})).status_code == 403
    assert uv_builds.asked == [] and builds.started == []
    async with _as(app, CREATOR) as creator:  # control: a builder's request is read (and this body refused)
        assert (await creator.post(VERSIONS, json={"bogus": 1})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_user_cannot_make_a_builder_runs_image_their_version(app: FastAPI, builds: Builds) -> None:
    """An image in the builder's package is held only by its builder version (docs/plan-builder-versions.md, B4a):
    refused before its provenance is asked about, nothing started."""
    image = "ghcr.io/biosimulations/compose-builder@sha256:" + "cd" * 32
    with override_settings(**WHOLE):
        async with _as(app, CREATOR) as creator:
            refused = await creator.post(VERSIONS, json={"image": image})
    assert refused.status_code == 422, refused.text
    assert "builder's package" in refused.json()["detail"]
    assert builds.started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_user_registers_their_ci_image_and_runs_it_alone(
    app: FastAPI, builds: Builds, uv_builds: Served, database_service: DatabaseServiceSQL
) -> None:
    async with _as(app, ADMIN) as admin:  # a version everyone sees, to compare the user's with
        everyones = (await admin.post(VERSIONS, json={"image": _digest(UV.image)})).json()["number"]
    async with _as(app, CREATOR) as creator:
        created = await creator.post(VERSIONS, json={"image": UV_IMAGE, "note": "my branch"})
        assert created.status_code == 201, created.text
        version = created.json()
        assert (version["state"], version["image"], version["created_by"]) == ("building", UV_IMAGE, CREATOR.subject)
        assert version["restricted_to"] == CREATOR.subject
        assert version["spec"] == {"provenance": UV_PROVENANCE.as_json()}  # what it was proven to be built from
        assert builds.started[1:] == [version["simulator_id"]]  # after the administrator's
        number, simulator_id = version["number"], version["simulator_id"]
        url = f"{VERSIONS}/{number}"
        assert (await creator.get(url)).json()["state"] == "ready"
        assert number in [v["number"] for v in (await creator.get(VERSIONS)).json()["versions"]]
        again = await creator.post(VERSIONS, json={"image": UV_IMAGE})
        assert again.status_code == 200 and again.json()["number"] == number
        # at the limit, asking again for their own version is not refused: it starts no new pull
        busy = await _restricted(database_service, PREBUILT, CREATOR, VersionState.BUILDING)
        with override_settings(user_versions_building_max=1):
            assert (await creator.post(VERSIONS, json={"image": UV_IMAGE})).status_code == 200
        await database_service.get_environments_db().set_state(busy.database_id, VersionState.RETIRED)
    # GitHub and ghcr.io were asked about that digest, anonymously
    assert any(r.url.path.endswith(f"/attestations/sha256:{UV_INDEX}") for r in uv_builds.asked)
    # a build of its image on record, so that the build routes have something to hide
    await database_service.get_hpc_db().insert_hpcrun(
        slurmjobid=None, job_type=JobType.BUILD_CONTAINER, ref_id=simulator_id, correlation_id=uuid.uuid4().hex
    )

    # to anyone else it does not exist: every route that names it answers as for a number never made
    for caller in (None, OTHER):
        async with _as(app, caller) as someone:
            assert number not in [v["number"] for v in (await someone.get(VERSIONS)).json()["versions"]]
            for answer in (
                await someone.get(url),
                await someone.get(f"{url}/export"),
                await someone.get(f"{url}/compliance"),
                await someone.get(f"{VERSIONS}/{everyones}", params={"against": number}),
            ):
                assert answer.status_code == 404, answer.text
            never = await someone.get(f"{VERSIONS}/99999")
            assert (await someone.get(url)).json()["detail"] == never.json()["detail"].replace("99999", str(number))
            retired = await someone.post(f"{url}/retire")
            assert retired.status_code == (401 if caller is None else 403)  # as for any version not theirs
            runs = await someone.get("/simulations", params={"environment_version": f"{ENVIRONMENT}@{number}"})
            assert runs.status_code == 400 and "No environment version" in runs.json()["detail"]
            # nor does its image, by the simulator it is
            for answer in (
                await someone.get(f"/registry/simulators/{simulator_id}"),
                await someone.get(f"/registry/simulators/{simulator_id}/images"),
                await someone.post(f"/registry/simulators/{simulator_id}/build"),
                await someone.get("/results/simulator/build/status", params={"simulator_id": simulator_id}),
            ):
                assert answer.status_code == 404, answer.text
            log = await someone.get("/results/simulator/build/log", params={"simulator_id": simulator_id})
            assert log.status_code == 404 and log.json()["detail"] == f"Simulator {simulator_id} not found."
            assert simulator_id not in [s["simulator_id"] for s in (await someone.get("/registry/simulators")).json()]
            listed = (await someone.get("/core/simulator/list")).json()["versions"]
            assert simulator_id not in [s["database_id"] for s in listed]
    assert builds.started[1:] == [simulator_id]  # the build route started nothing for them
    async with _as(app, CREATOR) as creator:  # to its creator, all of it is there
        simulator = (await creator.get(f"/registry/simulators/{simulator_id}")).json()
        assert simulator["versions"] == [{"environment": ENVIRONMENT, "number": number}]
        assert simulator_id in [s["simulator_id"] for s in (await creator.get("/registry/simulators")).json()]
        listed = (await creator.get("/core/simulator/list")).json()["versions"]
        assert simulator_id in [s["database_id"] for s in listed]
        assert (await creator.get(f"/registry/simulators/{simulator_id}/images")).status_code == 200
        status = await creator.get("/results/simulator/build/status", params={"simulator_id": simulator_id})
        assert status.status_code == 200, status.text
        log = await creator.get("/results/simulator/build/log", params={"simulator_id": simulator_id})
        assert log.status_code == 404 and log.json()["detail"] == f"No build log for simulator {simulator_id}."
        runs = await creator.get("/simulations", params={"environment_version": f"{ENVIRONMENT}@{number}"})
        assert runs.status_code == 200 and runs.json()["simulations"] == []
    async with _as(app, OTHER) as other:
        taken = await other.post(VERSIONS, json={"image": UV_IMAGE})
        assert taken.status_code == 409 and "another user's version" in taken.json()["detail"]
    async with _as(app, ADMIN) as admin:  # administrators see every version
        assert (await admin.get(url)).json()["restricted_to"] == CREATOR.subject
        assert number in [v["number"] for v in (await admin.get(VERSIONS)).json()["versions"]]

    # a run names it: its creator's runs may, anyone else's may not (as a version that does not exist), and runs that
    # name no version never get it
    for caller in (CREATOR, ADMIN):
        chosen, _ = await chosen_for(database_service, ENVIRONMENT, number, caller)
        assert chosen.number == number
        assert await resolve_versions(
            database_service, [f"{ENVIRONMENT}@{number}"], {ENVIRONMENT}, require_all=True, caller=caller
        ) == {ENVIRONMENT: number}
    for caller in (OTHER, None):
        with pytest.raises(VersionUnavailableError, match=f"there is no version {ENVIRONMENT}@{number}"):
            await chosen_for(database_service, ENVIRONMENT, number, caller)
        with pytest.raises(VersionUnavailableError, match="there is no version"):
            await resolve_versions(
                database_service, [f"{ENVIRONMENT}@{number}"], {ENVIRONMENT}, require_all=True, caller=caller
            )
    assert await database_service.get_environments_db().get_default(ENVIRONMENT) is None
    with pytest.raises(VersionUnavailableError):
        await version_for(database_service, ENVIRONMENT)  # no default: a user version is never taken for one

    async with _as(app, CREATOR) as creator:  # its creator may retire it
        retired = await creator.post(f"{url}/retire")
        assert retired.status_code == 200 and retired.json()["state"] == "retired"


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_an_image_that_is_not_proven_is_refused_and_nothing_is_recorded(
    app: FastAPI, builds: Builds, database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    environments_db = database_service.get_environments_db()
    before = await environments_db.list_versions(ENVIRONMENT)
    served = _serve(monkeypatch, biogears_served())  # viva-biogears' own user builds, as environments.yaml declares
    async with _as(app, CREATOR) as creator:
        unattested = await creator.post(VERSIONS, json={"image": BIOGEARS_IMAGE})
        assert unattested.status_code == 422 and "has no build provenance" in unattested.json()["detail"]
        elsewhere = await creator.post(VERSIONS, json={"image": UV_IMAGE})  # not viva-biogears' image repository
        assert elsewhere.status_code == 422 and "is not this environment's image repository" in elsewhere.text
        tagged = await creator.post(VERSIONS, json={"image": "ghcr.io/vivarium-collective/viva-biogears-compose:x"})
        assert tagged.status_code == 422 and "by digest" in tagged.text

        served.attestations("vivarium-collective/viva-biogears", BIOGEARS_IMAGE.rsplit(":", 1)[1], httpx.Response(503))
        unavailable = await creator.post(VERSIONS, json={"image": BIOGEARS_IMAGE})
        assert unavailable.status_code == 502 and "could not be asked" in unavailable.json()["detail"]
    assert await environments_db.list_versions(ENVIRONMENT) == before and builds.started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_user_has_at_most_so_many_versions_building(
    app: FastAPI, builds: Builds, uv_builds: Served, database_service: DatabaseServiceSQL
) -> None:
    """The limit is asked before GitHub is: a capped caller's request costs nothing. A version that is ready or failed
    frees its place; retiring one while it builds does not, since its pull goes on, so its creator cannot."""
    capped = _builder()
    building = await _restricted(database_service, PREBUILT, capped, VersionState.BUILDING)
    unknown = f"{UV.image}@sha256:{'0' * 64}"  # within the limit, then not in the registry
    retire = f"/registry/environments/{PREBUILT}/versions/{building.number}/retire"
    with override_settings(user_versions_building_max=1):
        async with _as(app, capped) as user:
            refused = await user.post(VERSIONS, json={"image": unknown})
            assert refused.status_code == 429 and refused.json()["detail"] == (
                "1 of your versions are building (at most 1): ask again once one of them is ready or failed"
            )
            assert uv_builds.asked == []
            still = await user.post(retire)
            assert still.status_code == 409 and "is building" in still.json()["detail"]
        async with _as(app, OTHER) as other:  # one caller's limit is theirs alone
            assert (await other.post(VERSIONS, json={"image": unknown})).status_code == 422
        await database_service.get_environments_db().set_state(building.database_id, VersionState.FAILED)
        async with _as(app, capped) as user:
            after = await user.post(VERSIONS, json={"image": unknown})
            assert after.status_code == 422 and "is not in the registry" in after.json()["detail"]
            assert (await user.post(retire)).status_code == 200  # failed: its creator may retire it


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_the_count_that_decides_is_taken_as_a_pull_starts(
    app: FastAPI,
    builds: Builds,
    uv_environment: tuple[str, Served],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count before GitHub is asked can be stale: another request of the caller's, at the same moment, may start a
    pull after it. The count that decides is taken again as the version is made, or as a failed one is started again,
    so the limit holds either way."""
    name, served = uv_environment
    versions = f"/registry/environments/{name}/versions"
    environments_db = database_service.get_environments_db()
    _stale_count(monkeypatch)

    late = _builder()  # asks for a new version while at the limit
    await _restricted(database_service, PREBUILT, late, VersionState.BUILDING)
    with override_settings(user_versions_building_max=1):
        async with _as(app, late) as user:
            refused = await user.post(versions, json={"image": UV_IMAGE})
            assert refused.status_code == 429, refused.text
    assert served.asked and await environments_db.list_versions(name) == []  # GitHub was asked; nothing was made

    capped = _builder()  # asks again for their failed version while at the limit
    builds.failing = True
    async with _as(app, capped) as user:
        made = await user.post(versions, json={"image": UV_IMAGE})
        assert made.status_code == 201, made.text
        assert (await user.get(f"{versions}/{made.json()['number']}")).json()["state"] == "failed"
    builds.failing = False
    started = list(builds.started)
    await _restricted(database_service, PREBUILT, capped, VersionState.BUILDING)
    with override_settings(user_versions_building_max=1):
        async with _as(app, capped) as user:
            again = await user.post(versions, json={"image": UV_IMAGE})
            assert again.status_code == 429, again.text
    (failed,) = await environments_db.list_versions(name)
    assert failed.state == VersionState.FAILED and builds.started == started  # refused before its pull
    with override_settings(user_versions_building_max=2):
        async with _as(app, capped) as user:
            restarted = await user.post(versions, json={"image": UV_IMAGE})
            assert restarted.status_code == 200 and restarted.json()["state"] == "building", restarted.text
    assert builds.started == [*started, failed.simulator_id]


@pytest.mark.asyncio
async def test_one_callers_new_versions_take_turns_at_the_limit(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests at the same moment, in different environments (so the environment's own lock does not order them):
    one is made, the others are refused, as each counts what the one before it made. Each request, once it has
    counted, is held until every one has counted or a moment has passed: so without the lock on the caller all of them
    would count none building, and all be made."""
    environments_db = database_service.get_environments_db()
    subject = f"auth0|{uuid.uuid4().hex}"
    requests = []
    for _ in range(6):  # each its own image, its simulator made first, so that only the versions are made together
        image = _digest()
        simulator = await simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
        source = VersionSource(image=image, created_by=subject, restricted_to=subject)
        requests.append((f"turns-{uuid.uuid4().hex[:8]}", simulator.database_id, source))

    counted = _held_counts(monkeypatch, len(requests))
    outcomes = await asyncio.gather(
        *(environments_db.create_version(n, "prebuilt", s, source, building_cap=1) for n, s, source in requests),
        return_exceptions=True,
    )
    made = [o for o in outcomes if isinstance(o, tuple)]
    refused = [o for o in outcomes if isinstance(o, TooManyBuildingError)]
    assert len(made) == 1 and len(refused) == len(requests) - 1, outcomes
    assert counted == [0, 1, 1, 1, 1, 1]  # each counted after the one before it was made
    assert await environments_db.building_for(subject) == 1


@pytest.mark.asyncio
async def test_a_failed_version_asked_for_twice_at_once_is_started_once(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second request finds it started already: it is neither refused for the first one's start nor counted."""
    environments_db = database_service.get_environments_db()
    creator = _builder()
    failed = await _restricted(database_service, PREBUILT, creator, VersionState.FAILED)
    await _restricted(database_service, PREBUILT, creator, VersionState.BUILDING)
    counted = _held_counts(monkeypatch, 2)
    again = [environments_db.build_again(failed.database_id, building_cap=2) for _ in range(2)]
    assert await asyncio.gather(*again, return_exceptions=True) == [None, None]
    assert counted == [1]  # the first counted; the second found it building and counted nothing
    assert await environments_db.building_for(creator.subject) == 2


@pytest.mark.asyncio
async def test_a_failed_version_started_again_counts_toward_the_limit(database_service: DatabaseServiceSQL) -> None:
    environments_db = database_service.get_environments_db()
    creator = _builder()
    failed = await _restricted(database_service, PREBUILT, creator, VersionState.FAILED)
    await _restricted(database_service, PREBUILT, creator, VersionState.BUILDING)

    async def state() -> VersionState:
        version = await environments_db.get_version(failed.database_id)
        assert version is not None
        return version.state

    with pytest.raises(TooManyBuildingError):
        await environments_db.build_again(failed.database_id, building_cap=1)
    assert await state() == VersionState.FAILED
    await environments_db.build_again(failed.database_id, building_cap=2)
    assert await state() == VersionState.BUILDING
    # started already (by a request at the same moment): neither counted against itself nor started again
    await environments_db.build_again(failed.database_id, building_cap=1)
    assert await state() == VersionState.BUILDING and await environments_db.building_for(creator.subject) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_an_administrator_makes_a_user_version_everyones_by_making_it_the_default(
    app: FastAPI, builds: Builds, database_service: DatabaseServiceSQL
) -> None:
    version = await _restricted(database_service, PREBUILT, CREATOR, VersionState.READY)
    url = f"/registry/environments/{PREBUILT}/versions/{version.number}"
    async with _as(app, OTHER) as other:
        assert (await other.get(url)).status_code == 404
        refused = await other.put(f"/registry/environments/{PREBUILT}/default", json={"number": version.number})
        assert refused.status_code == 403
    async with _as(app, CREATOR) as creator:  # its creator cannot make it everyone's
        refused = await creator.put(f"/registry/environments/{PREBUILT}/default", json={"number": version.number})
        assert refused.status_code == 403
    async with _as(app, ADMIN) as admin:
        made = await admin.put(f"/registry/environments/{PREBUILT}/default", json={"number": version.number})
        assert made.status_code == 200, made.text
    async with _as(app, OTHER) as other:
        promoted = await other.get(url)
        assert promoted.status_code == 200 and promoted.json()["restricted_to"] is None
    chosen, _ = await version_for(database_service, PREBUILT)
    assert chosen.number == version.number and chosen.restricted_to is None
    async with _as(app, CREATOR) as creator:  # no longer only theirs: retiring it is an administrator's
        assert (await creator.post(f"{url}/retire")).status_code == 403


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_an_administrators_version_is_made_as_before(
    app: FastAPI, builds: Builds, uv_builds: Served, database_service: DatabaseServiceSQL
) -> None:
    """An administrator's image is not looked up on GitHub and the version is no one's alone, user builds or not."""
    image = _digest(UV.image)
    async with _as(app, ADMIN) as admin:
        created = await admin.post(VERSIONS, json={"image": image})
    assert created.status_code == 201, created.text
    assert created.json()["restricted_to"] is None and created.json()["spec"] is None
    assert uv_builds.asked == []
    async with _as(app, OTHER) as other:
        assert (await other.get(f"{VERSIONS}/{created.json()['number']}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_run_names_a_user_version_only_as_its_creator(
    app: FastAPI, builds: Builds, database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`POST /simulation/run` with the version's number: its creator's run is made in it, also while the environment
    has no default (so nothing else of it is offered); anyone else is answered as for a number never made. The run is
    recorded and queued, as on the service; SLURM is never reached (as tests/api/test_private_entries.py's are)."""
    for name in ("get_simulation_service", "get_job_monitor"):
        monkeypatch.setattr(simulation_router, name, lambda: object())
    version = await _restricted(database_service, ENVIRONMENT, CREATOR, VersionState.READY)
    assert await database_service.get_environments_db().get_default(ENVIRONMENT) is None  # no other way in
    document = ("doc.pbg", json.dumps({"state": {}}).encode(), "application/json")

    async def run(caller: FakeCaller | None, **params: int) -> httpx.Response:
        async with _signed_in(app, caller) as client:
            return await client.post(
                "/simulation/run", params={"environment": ENVIRONMENT, **params}, files={"uploaded_file": document}
            )

    ran = await run(CREATOR, environment_version=version.number)
    assert ran.status_code == 200, ran.text
    row = await database_service.get_simulator_db().get_simulation_row(ran.json()["simulation_database_id"])
    assert row is not None and row.simulation.environment_version_id == version.database_id
    assert row.simulation.labels["environment_version"] == version.label
    for caller in (OTHER, None):
        refused = await run(caller, environment_version=version.number)
        assert refused.status_code == 400 and refused.json()["detail"] == f"there is no version {version.label}"
    unnumbered = await run(CREATOR)  # with no number, its default; it has none
    assert unnumbered.status_code == 400 and "is offered here" in unnumbered.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_user_asking_for_everyones_version_gets_it_as_it_is(
    app: FastAPI, builds: Builds, uv_environment: tuple[str, Served], database_service: DatabaseServiceSQL
) -> None:
    """An administrator's version of the image is everyone's: a user's request for the same image is answered with it,
    and starts nothing in it, not even the pull of one that failed."""
    name, _ = uv_environment
    versions = f"/registry/environments/{name}/versions"
    builds.failing = True
    async with _as(app, ADMIN) as admin:
        made = await admin.post(versions, json={"image": UV_IMAGE})
        assert made.status_code == 201, made.text
    builds.failing = False
    started = list(builds.started)
    async with _as(app, CREATOR) as creator:
        given = await creator.post(versions, json={"image": UV_IMAGE})
    assert given.status_code == 200, given.text
    assert (given.json()["number"], given.json()["state"]) == (made.json()["number"], "failed")
    assert given.json()["restricted_to"] is None and builds.started == started
    (version,) = await database_service.get_environments_db().list_versions(name)
    assert version.state == VersionState.FAILED


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_an_environment_hidden_from_the_caller_takes_no_user_version_from_them(
    app: FastAPI, builds: Builds, uv_builds: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A private repository's environment, to a caller without its role, is not found (registry/access.py), here too,
    and GitHub is not asked."""

    async def private(database_service: object, roles: frozenset[str]) -> frozenset[str]:
        return frozenset({ENVIRONMENT})

    monkeypatch.setattr(registry_router, "hidden_environments", private)
    async with _as(app, CREATOR) as creator:
        hidden = await creator.post(VERSIONS, json={"image": UV_IMAGE})
    assert hidden.status_code == 404 and hidden.json()["detail"] == f"no environment {ENVIRONMENT!r}"
    assert uv_builds.asked == [] and builds.started == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_an_image_that_is_also_everyones_version_shows_only_the_versions_the_caller_may_see(
    app: FastAPI, builds: Builds, database_service: DatabaseServiceSQL
) -> None:
    """One image, everyone's version of one environment and a user's version of another: its simulator is there for
    everyone, and lists the user's version to its creator alone."""
    image = _digest()
    everyones = await _restricted(database_service, PREBUILT, None, VersionState.READY, image)
    mine = await _restricted(database_service, ENVIRONMENT, CREATOR, VersionState.READY, image)
    simulator_id = mine.simulator_id
    assert simulator_id is not None and everyones.simulator_id == simulator_id
    shared = {"environment": PREBUILT, "number": everyones.number}
    for caller, seen in ((OTHER, [shared]), (CREATOR, [{"environment": ENVIRONMENT, "number": mine.number}, shared])):
        async with _as(app, caller) as client:
            one = await client.get(f"/registry/simulators/{simulator_id}")
            assert one.status_code == 200 and sorted(one.json()["versions"], key=str) == sorted(seen, key=str)
            listed = {s["simulator_id"]: s["versions"] for s in (await client.get("/registry/simulators")).json()}
            assert sorted(listed[simulator_id], key=str) == sorted(seen, key=str)


@pytest.mark.asyncio
@pytest.mark.usefixtures("allowed")
async def test_a_user_registers_viva_biogears_image_its_ci_built_from_their_branch(
    app: FastAPI, builds: Builds, database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole path with nothing pointed elsewhere: viva-biogears as environments.yaml declares it, and the image its
    compose-image workflow built and attested from a branch's commit (GitHub and ghcr.io answering as captured)."""
    _serve(monkeypatch, biogears_served())
    creator = _builder()
    async with _as(app, creator) as user:
        made = await user.post(
            VERSIONS, json={"image": BIOGEARS_ATTESTED_IMAGE, "note": "feat/compose-image-on-dispatch"}
        )
        assert made.status_code == 201, made.text
        version = made.json()
        assert version["restricted_to"] == creator.subject and version["image"] == BIOGEARS_ATTESTED_IMAGE
        assert version["spec"] == {"provenance": BIOGEARS_PROVENANCE.as_json()}
        assert (await user.get(f"{VERSIONS}/{version['number']}")).json()["state"] == "ready"
    async with _as(app, OTHER) as other:
        assert (await other.get(f"{VERSIONS}/{version['number']}")).status_code == 404
