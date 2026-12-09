"""A builder's own commit, as a builder version (docs/plan-builder-versions.md, B1, B2, B6, B8): on a service with a
builder repository, a holder of the builder role makes a version of the mash-up of exactly some entries through
`POST /registry/mash-ups/versions`, each entry it moves at a commit on a branch of the entry's own repository,
whatever the entry's `updates` flag. The version is restricted to them, never locked or built in this cluster, and
its run is started on GitHub at once; an administrator's version is still built here, as before.

GitHub's commits API answers as captured (tests/environments/test_branch_commits.py); the builder App's dispatch, as
GitHub's documentation gives it (tests/fixtures/builder_fixtures.py). The routes, the service's rules and the database
are real; the cluster's lock and build are replaced, and asked whether they were started."""

import asyncio
import contextlib
import datetime
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from compose_api.api.routers import registry as registry_router
from compose_api.authorization import get_caller
from compose_api.config import BuilderRoleRepository, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import EnvironmentsORMExecutor, VersionSource
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import builder, lifecycle, source_credentials
from compose_api.environments import service as environment_service
from compose_api.environments.builder_tokens import RUN_MINUTES
from compose_api.registry.manifest import Manifest, RegistryEntry, load_manifest
from compose_api.simulation.models import EnvironmentVersion, NewMashUpVersion, VersionState
from tests.api.test_builder_failure import _made_at
from tests.environments.test_branch_commits import (
    ADMIN,
    BRANCH,
    ENTRY,
    MANIFEST_COMMIT,
    ON_A_BRANCH,
    OTHERS,
    PRIVATE_ROLE,
    REPOSITORY,
    _body,
    _Caller,
    _flagged,
    _nothing_was_made,
    _versions,
)
from tests.environments.test_branch_commits import github as github
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import RUN, FakeBuilderGitHub

MASH_UPS = "/registry/mash-ups/versions"
BUILDER_ROLE = "env-builder"
BUILDER = _Caller(subject="auth0|student", roles=frozenset({"user", BUILDER_ROLE}))
SIGNED_IN = _Caller(subject="auth0|someone", roles=frozenset({"user"}))


@pytest.fixture
def built_here(monkeypatch: pytest.MonkeyPatch) -> list[EnvironmentVersion]:
    """The versions this cluster was asked to lock and build (`lifecycle.resolve_and_build`), which do not start."""
    started: list[EnvironmentVersion] = []

    async def resolve_and_build(version: EnvironmentVersion) -> None:
        started.append(version)

    monkeypatch.setattr(lifecycle, "resolve_and_build", resolve_and_build)
    return started


def _api(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    from compose_api import dependencies

    for service in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(dependencies, service, lambda: None)
    app = FastAPI()
    app.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    return app


@pytest.fixture
def api(
    builder_github: FakeBuilderGitHub, built_here: list[EnvironmentVersion], monkeypatch: pytest.MonkeyPatch
) -> Iterator[FastAPI]:
    """The registry routes on a service with a builder repository (``builder_github``) and the builder role."""
    with override_settings(environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE):
        yield _api(monkeypatch)


async def _post(app: FastAPI, body: dict[str, Any], caller: _Caller | None) -> httpx.Response:
    """POST the body as ``caller``; the route's background tasks have run when it returns (Starlette runs them before
    the ASGI call ends)."""

    async def signed_in() -> _Caller | None:
        return caller

    app.dependency_overrides[get_caller] = signed_in
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.post(MASH_UPS, json=body)


async def _stored(database_service: DatabaseServiceSQL, version_id: int) -> EnvironmentVersion:
    stored = await database_service.get_environments_db().get_version(version_id)
    assert stored is not None
    return stored


@pytest.mark.asyncio
async def test_a_builders_branch_commit_is_a_builder_version_whose_run_is_started_on_github(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry no `updates` flag lets move (B2: the flag is not required), at a commit on a branch of its own
    repository: the version is the builder's alone, its run started on GitHub, and nothing locked or built here."""
    manifest_commit = _flagged(monkeypatch, None)
    created = await _post(api, _body(), BUILDER)
    assert created.status_code == 201, created.text
    version = created.json()
    assert (version["state"], version["restricted_to"]) == ("resolving", BUILDER.subject)
    assert version["spec"]["moved"] == {ENTRY: {"from": manifest_commit, "to": ON_A_BRANCH, "branch": BRANCH}}
    # the commit was checked on the branch of the entry's own repository, as an administrator's is
    assert [r.url.path for r in github] == [
        f"{REPOSITORY}/branches/{BRANCH}",
        f"{REPOSITORY}/compare/{ON_A_BRANCH}...{ON_A_BRANCH}",
    ]
    stored = await _stored(database_service, version["database_id"])
    assert stored.state == VersionState.RESOLVING  # until its run's verified report
    assert stored.spec is not None and stored.spec["builder"]["run_id"] == RUN
    [(_, _, dispatched)] = builder_github.dispatched
    assert dispatched == {"ref": "main", "inputs": {"version": stored.label}}
    assert built_here == []  # never locked or built in this cluster (B3, B4a)
    assert await database_service.get_environments_db().get_default(stored.environment) is None


@pytest.mark.asyncio
async def test_an_administrators_version_is_still_built_here(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, "branches")
    created = await _post(api, _body(), ADMIN)
    assert created.status_code == 201, created.text
    assert "builder" not in created.json()["spec"]
    assert [v.database_id for v in built_here] == [created.json()["database_id"]]
    assert builder_github.dispatched == [] and builder_github.minted == []


@pytest.mark.asyncio
async def test_a_builder_names_the_branch_of_every_commit(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare commit is what an entry flagged `main` or `tags` moves to, for everyone: a builder's is on a branch."""
    _flagged(monkeypatch, "main")
    refused = await _post(api, _body(branch=None), BUILDER)
    assert refused.status_code == 422 and "name the branch the commit is on" in refused.json()["detail"]
    assert github == [] and builder_github.dispatched == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_builder_version_moves_something(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The manifest's own commit, given on a branch that holds it, moves nothing: the shared version is that one."""
    _flagged(monkeypatch, None)
    refused = await _post(api, _body(MANIFEST_COMMIT, "main"), BUILDER)
    assert refused.status_code == 422 and "no entry moves off the manifest's commit" in refused.json()["detail"]
    assert builder_github.dispatched == []
    await _nothing_was_made(database_service)


def _marked_private(monkeypatch: pytest.MonkeyPatch, private: dict[str, str]) -> None:
    """The manifest with ``private``'s entries private (entry id to its access role), and ENTRY with no flag: a builder
    needs none."""

    def changed(entry: RegistryEntry) -> RegistryEntry:
        update: dict[str, Any] = {"updates": None} if entry.id == ENTRY else {}
        if entry.id in private:
            update["access_role"] = private[entry.id]
        return entry.model_copy(update=update)

    marked = Manifest(entries=[changed(e) for e in load_manifest().entries])
    monkeypatch.setattr(environment_service, "load_manifest", lambda: marked)
    monkeypatch.setattr(lifecycle, "load_manifest", lambda: marked)


#: a private builder repository for PRIVATE_ROLE, in its entries' organization
ROLE_REPOSITORY = BuilderRoleRepository(
    role=PRIVATE_ROLE, repository="private-lab/compose-builder-private", repository_id="905300", owner_id="77300"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [True, False], ids=["the entry moved", "an entry it comes with"])
async def test_a_private_entrys_builder_version_is_built_in_its_roles_private_repository(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
) -> None:
    """Falsified if a private entry's version is dispatched to the public builder repository, whose logs and package
    are public: it goes to its role's private repository, with a token for that repository alone, and records it."""
    _marked_private(monkeypatch, {ENTRY if moved else OTHERS[0]: PRIVATE_ROLE})

    async def token_for(sources: Any, min_lifetime: int = 0) -> str:  # its private sources' reading is tested apart
        return "ghs_sources"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    owner, name = ROLE_REPOSITORY.repository.split("/")
    builder_github.installed[owner] = {name}
    holder = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE})
    with override_settings(builder_role_repositories=[ROLE_REPOSITORY]):
        created = await _post(api, _body(), holder)
    assert created.status_code == 201, created.text
    [(path, _, _)] = builder_github.dispatched
    assert path.startswith(f"/repos/{ROLE_REPOSITORY.repository}/actions/workflows/")
    assert builder_github.minted[-1] == {"repositories": [name], "permissions": {"actions": "write"}}
    stored = await _stored(database_service, created.json()["database_id"])
    assert stored.spec is not None
    record = stored.spec["builder"]
    assert (record["repository"], record["repository_id"], record["role"]) == (
        ROLE_REPOSITORY.repository,
        ROLE_REPOSITORY.repository_id,
        PRIVATE_ROLE,
    )
    assert built_here == []


@pytest.mark.asyncio
async def test_a_private_entrys_version_is_not_started_in_its_roles_repository_once_that_is_public(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a run is started in a role's repository that GitHub says is public (made so after it was
    configured): its logs and artifacts would be public. Asked before the dispatch, so no run and no minute is spent."""
    _marked_private(monkeypatch, {ENTRY: PRIVATE_ROLE})

    async def token_for(sources: Any, min_lifetime: int = 0) -> str:
        return "ghs_sources"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    owner, name = ROLE_REPOSITORY.repository.split("/")
    builder_github.installed[owner] = {name}
    ids = {"id": int(ROLE_REPOSITORY.repository_id), "owner": {"id": int(ROLE_REPOSITORY.owner_id)}}
    builder_github.repositories[ROLE_REPOSITORY.repository] = (200, {**ids, "private": False})
    holder = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE})
    with override_settings(builder_role_repositories=[ROLE_REPOSITORY]):
        created = await _post(api, _body(), holder)
    assert created.status_code == 201, created.text
    stored = await _stored(database_service, created.json()["database_id"])
    assert (stored.state, stored.failure) == (
        VersionState.FAILED,
        f"its build could not be started: {ROLE_REPOSITORY.repository} is public: no run is started in it",
    )
    assert builder_github.dispatched == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("private", "configured", "said"),
    [
        ({ENTRY: PRIVATE_ROLE}, False, f"no private builder repository for {PRIVATE_ROLE}"),
        ({OTHERS[0]: PRIVATE_ROLE}, False, f"no private builder repository for {PRIVATE_ROLE}"),
        ({ENTRY: PRIVATE_ROLE, OTHERS[0]: "other-role"}, True, "need one access role, not 2"),
    ],
    ids=["the entry moved, no repository", "an entry it comes with, no repository", "two roles"],
)
async def test_a_private_entrys_builder_version_with_no_repository_of_its_own_is_refused(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    private: dict[str, str],
    configured: bool,
    said: str,
) -> None:
    """Refused before GitHub is asked about any commit, and before any credential of the service's is minted, though
    the builder holds every role: with no private builder repository for its role, it would be built in public; with
    entries of two roles, one role's repository would hold the other's code."""
    _marked_private(monkeypatch, private)
    holder = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | set(private.values()))
    with override_settings(builder_role_repositories=[ROLE_REPOSITORY] if configured else []):
        refused = await _post(api, _body(), holder)
    assert refused.status_code == 422 and said in refused.json()["detail"]
    assert github == []
    assert builder_github.dispatched == [] and builder_github.minted == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_builders_versions_being_built_are_capped_while_their_runs_build_them(
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A builder version is `resolving` for as long as its run lasts on GitHub, up to a day: it holds one of its
    creator's `user_versions_building_max` all that time (B8), and another's versions do not."""
    _flagged(monkeypatch, None)
    with override_settings(
        environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE, user_versions_building_max=1
    ):
        app = _api(monkeypatch)
        first = await _post(app, _body(), BUILDER)
        assert first.status_code == 201, first.text
        refused = await _post(app, _body(), BUILDER)
        assert refused.status_code == 429, refused.text
        assert refused.json()["detail"].endswith("ask again once one of them is ready or failed")
        other = _Caller(subject="auth0|another-student", roles=BUILDER.roles)
        assert (await _post(app, _body(), other)).status_code == 201
    assert len(builder_github.dispatched) == 2
    makers = sorted(v.restricted_to or "" for v in await _versions(database_service))
    assert makers == sorted([BUILDER.subject, other.subject])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "status", "detail"),
    [
        (None, 401, "sign in"),
        (SIGNED_IN, 403, "the environment builder role"),
    ],
    ids=["anonymous", "signed in, not a builder"],
)
async def test_only_a_builder_or_an_administrator_may_make_one(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    caller: _Caller | None,
    status: int,
    detail: str,
) -> None:
    _flagged(monkeypatch, None)
    refused = await _post(api, _body(), caller)
    assert refused.status_code == status and detail in refused.json()["detail"]
    assert github == [] and builder_github.dispatched == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_without_a_builder_repository_the_route_is_the_administrators_alone(
    github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The builder role is named, but there is nowhere to build a builder's commit: a builder is refused, as before
    builder versions."""
    _flagged(monkeypatch, "branches")
    with override_settings(environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE):
        refused = await _post(_api(monkeypatch), _body(), BUILDER)
    assert refused.status_code == 403 and "environment administrator" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_version_is_dispatched_once_and_keeps_its_first_run(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Started again (a task run twice), the version is given no second run, and is not failed for it: its run goes
    on, and only its report is taken (`builder.awaiting`)."""
    _flagged(monkeypatch, None)
    created = await _post(api, _body(), BUILDER)
    assert created.status_code == 201, created.text
    version = await _stored(database_service, created.json()["database_id"])
    await builder.start(database_service, version)
    assert len(builder_github.dispatched) == 1
    stored = await _stored(database_service, version.database_id)
    assert stored.state == VersionState.RESOLVING and stored.spec is not None
    assert stored.spec["builder"]["run_id"] == RUN


@pytest.mark.asyncio
async def test_a_run_is_recorded_only_on_a_resolving_version_with_none(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two dispatches at once both pass the first check: the second run found when it is recorded is not the
    version's, and the first stays."""
    _flagged(monkeypatch, None)
    created = await _post(api, _body(), BUILDER)
    environments_db = database_service.get_environments_db()
    version_id = created.json()["database_id"]
    first = (await _stored(database_service, version_id)).spec
    assert first is not None
    assert not await environments_db.set_builder_run(version_id, {**first["builder"], "run_id": "99"})
    assert (await _stored(database_service, version_id)).spec == first


@pytest.mark.asyncio
async def test_a_builder_version_is_one_from_its_creation_before_its_dispatch(
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Made, and not dispatched yet (its task not run, or the service restarted in between): it is a builder version
    already, so its deadline fails it if no run is ever recorded (`builder.watch_runs`), and it holds none of this
    cluster's slots for locking and building mash-ups."""
    _flagged(monkeypatch, None)
    request = NewMashUpVersion.model_validate(_body())
    version = await lifecycle.mash_up_version(database_service, request, BUILDER.subject, BUILDER.roles, builder=True)
    stored = await _stored(database_service, version.database_id)
    assert stored.spec is not None and stored.spec["builder"] == {}
    assert await builder.from_builder(database_service, stored)
    assert await lifecycle._builds_under_way(database_service) == 0
    assert builder_github.dispatched == []


async def _call(app: FastAPI, method: str, path: str, caller: _Caller | None, body: Any = None) -> httpx.Response:
    async def signed_in() -> _Caller | None:
        return caller

    app.dependency_overrides[get_caller] = signed_in
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.request(method, path, json=body)


@pytest.mark.asyncio
async def test_with_a_builder_repository_but_no_builder_role_the_route_is_the_administrators(
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment that sets up the builder repository before naming the role: administrators make versions here, as
    before; a holder of a role the service does not name is no builder."""
    _flagged(monkeypatch, "branches")
    with override_settings(environment_admin_role="env-admin"):
        app = _api(monkeypatch)
        refused = await _post(app, _body(), BUILDER)
        assert refused.status_code == 403 and "environment administrator" in refused.json()["detail"]
        created = await _post(app, _body(), ADMIN)
    assert created.status_code == 201, created.text
    assert [v.database_id for v in built_here] == [created.json()["database_id"]]
    assert builder_github.dispatched == []


@pytest.mark.asyncio
async def test_a_builder_retires_their_version_only_once_its_run_is_over(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retiring stops neither its run on GitHub nor a pull: while it resolves it keeps its place under its creator's
    `user_versions_building_max`, so making and retiring versions cannot start runs without end."""
    _flagged(monkeypatch, None)
    created = (await _post(api, _body(), BUILDER)).json()
    path = f"/registry/environments/{created['environment']}/versions/{created['number']}/retire"
    refused = await _call(api, "POST", path, BUILDER)
    assert refused.status_code == 409 and "is resolving: retire it once it is ready or failed" in refused.text
    stored = await _stored(database_service, created["database_id"])
    assert stored.state == VersionState.RESOLVING
    await database_service.get_environments_db().set_failure(created["database_id"], "its run ended")
    assert (await _call(api, "POST", path, BUILDER)).status_code == 200


async def _make_ready(database_service: DatabaseServiceSQL, version_id: int) -> None:
    """The version as its pulled image leaves it (`lifecycle.build_version`): set here, as the state the test starts
    from; the route under test reads it."""
    environments_db = database_service.get_environments_db()
    assert isinstance(environments_db, EnvironmentsORMExecutor)
    async with environments_db.async_session_maker() as session, session.begin():
        version = await session.get(ORMEnvironmentVersion, version_id)
        assert version is not None
        version.state = VersionState.READY.value


@pytest.mark.asyncio
async def test_a_builder_version_is_never_made_the_default(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B6: its code is unreviewed and its verdicts are its run's claims, so an administrator cannot make it everyone's:
    it stays restricted to its creator. An administrator's version of the same mash-up can be."""
    _flagged(monkeypatch, "branches")
    built = (await _post(api, _body(), BUILDER)).json()
    await _make_ready(database_service, built["database_id"])
    path = f"/registry/environments/{built['environment']}/default"
    refused = await _call(api, "PUT", path, ADMIN, {"number": built["number"]})
    assert refused.status_code == 409 and "code is a builder's" in refused.json()["detail"]
    stored = await _stored(database_service, built["database_id"])
    assert stored.restricted_to == BUILDER.subject
    assert await database_service.get_environments_db().get_default(built["environment"]) is None
    admins = (await _post(api, _body(), ADMIN)).json()
    await _make_ready(database_service, admins["database_id"])
    made = await _call(api, "PUT", path, ADMIN, {"number": admins["number"]})
    assert made.status_code == 200, made.text


@pytest.mark.asyncio
async def test_a_builder_over_the_limit_is_refused_before_github_is_asked(
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, None)
    with override_settings(
        environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE, user_versions_building_max=1
    ):
        app = _api(monkeypatch)
        assert (await _post(app, _body(), BUILDER)).status_code == 201
        asked = len(github)
        refused = await _post(app, _body(), BUILDER)
    assert refused.status_code == 429
    assert len(github) == asked  # the commit was not checked again
    assert len(await _versions(database_service)) == 1


@pytest.mark.asyncio
async def test_a_private_version_whose_roles_repository_is_gone_fails_and_is_never_built_in_public(
    builder_github: FakeBuilderGitHub, database_service: DatabaseServiceSQL
) -> None:
    """Falsified if a version recorded for a role falls back to the public builder repository when that role's is no
    longer configured when its run is started: its private code would be built where its logs and package are public."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name({ENTRY, *OTHERS})
    await environments_db.ensure_mash_up(name, sorted({ENTRY, *OTHERS}))
    source = VersionSource(
        spec={"builder": {"role": PRIVATE_ROLE}},
        origin="registry",
        created_by=BUILDER.subject,
        restricted_to=BUILDER.subject,
    )
    version = await environments_db.create_resolving(name, "mash-up", source)
    await builder.start(database_service, version)  # `builder_role_repositories` empty: its role's is gone
    stored = await _stored(database_service, version.database_id)
    assert (stored.state, stored.failure) == (
        VersionState.FAILED,
        "its build could not be started: this service has no builder repository for it",
    )
    assert (builder_github.dispatched, builder_github.minted) == ([], [])


@pytest.mark.asyncio
async def test_private_builds_are_refused_past_the_months_minutes_and_a_measured_run_frees_the_rest(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a private build is made when its run, at its longest, would take the month's private builds past
    their ceiling (its organization's minutes would run out, or be billed), or if a run measured at fewer minutes still
    holds its longest: each run is counted at `RUN_MINUTES` until its minutes are measured."""
    _marked_private(monkeypatch, {ENTRY: PRIVATE_ROLE})

    async def token_for(sources: Any, min_lifetime: int = 0) -> str:
        return "ghs_sources"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    owner, name = ROLE_REPOSITORY.repository.split("/")
    builder_github.installed[owner] = {name}
    holder = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE})
    settings = {
        "builder_role_repositories": [ROLE_REPOSITORY],
        "builder_private_minutes_max": RUN_MINUTES + 20,
        "user_versions_building_max": 5,
    }
    with override_settings(**settings):
        first = await _post(api, _body(), holder)
        refused = await _post(api, _body(), holder)
    assert first.status_code == 201, first.text
    assert refused.status_code == 429
    said = f"this month's private builds have counted {RUN_MINUTES} of their {RUN_MINUTES + 20} minutes"
    assert said in refused.json()["detail"]
    assert len(builder_github.dispatched) == 1
    await database_service.get_environments_db().note_builder(first.json()["database_id"], minutes=20)
    # made just before this month began (UTC), its run may have spent its minutes in this month: they count
    now = datetime.datetime.now(datetime.UTC)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    first_version = await _stored(database_service, first.json()["database_id"])
    await _made_at(database_service, first_version, month - datetime.timedelta(minutes=10))
    with override_settings(**{**settings, "builder_private_minutes_max": RUN_MINUTES + 19}):
        short = await _post(api, _body(), holder)
    assert short.status_code == 429, short.text
    with override_settings(**settings):
        second = await _post(api, _body(), holder)
    assert second.status_code == 201, second.text  # 20 measured + one more at its longest: within the ceiling


@pytest.mark.asyncio
async def test_a_public_builder_version_spends_none_of_the_private_minutes(
    api: FastAPI, github: list[httpx.Request], builder_github: FakeBuilderGitHub
) -> None:
    """Falsified if a version built in the public builder repository, whose runs spend no paid minutes, is counted
    against (or refused by) the month's private minutes."""
    with override_settings(builder_private_minutes_max=1):
        created = await _post(api, _body(), BUILDER)
    assert created.status_code == 201, created.text


@pytest.mark.asyncio
async def test_two_private_builds_asked_at_once_with_room_for_one_make_one(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if two people's requests at the same moment, of two mash-ups (each mash-up's requests take turns
    already), with the month's minutes left for one run, both make a private build (each counted before the other's
    version was made): the ceiling would be passed by a run. Each count
    waits (three seconds at most) for the other's, so without the lock both are taken before either version is made."""
    _marked_private(monkeypatch, {ENTRY: PRIVATE_ROLE})
    count = EnvironmentsORMExecutor._private_minutes
    counts: list[int] = []
    both = asyncio.Event()

    async def counted_together(session: Any, run: int, since: datetime.datetime) -> int:
        counts.append(await count(session, run, since))
        if len(counts) == 2:
            both.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 3)
        return counts[-1]

    monkeypatch.setattr(EnvironmentsORMExecutor, "_private_minutes", staticmethod(counted_together))

    async def token_for(sources: Any, min_lifetime: int = 0) -> str:
        return "ghs_sources"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    owner, name = ROLE_REPOSITORY.repository.split("/")
    builder_github.installed[owner] = {name}
    callers = {
        subject: _Caller(subject=subject, roles=BUILDER.roles | {PRIVATE_ROLE})
        for subject in ("auth0|student-a", "auth0|student-b")
    }

    async def signed_in(request: Request) -> _Caller | None:
        return callers[request.headers["x-caller"]]

    api.dependency_overrides[get_caller] = signed_in
    another = {**_body(), "with": [o for o in OTHERS if o != "viva-basic-processes"]}  # one no other entry needs
    with override_settings(builder_role_repositories=[ROLE_REPOSITORY], builder_private_minutes_max=RUN_MINUTES + 20):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as client:
            answers = await asyncio.gather(
                *(
                    client.post(MASH_UPS, json=body, headers={"x-caller": subject})
                    for subject, body in zip(callers, (_body(), another), strict=True)
                )
            )
    assert sorted(answer.status_code for answer in answers) == [201, 429], [
        (answer.status_code, answer.json().get("environment") or answer.json().get("detail")) for answer in answers
    ]
    assert len(builder_github.dispatched) == 1
    refused = next(answer for answer in answers if answer.status_code == 429)
    assert "this month's private builds have counted" in refused.json()["detail"]
