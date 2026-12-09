"""`POST /registry/mash-ups/versions/check`: whether `POST /registry/mash-ups/versions` would make a version, asked
before its commits are pushed, so a client (the workbench's Commit and build first) tells a person before it commits
whether this service will build it, in the service's own words. The same request is checked by the same rules with
the same answers, but nothing is made and GitHub is not asked: only GitHub's own answer, that each commit is on its
branch of the entry's own repository, waits for the request itself.

Each refusal is asked of both routes: the check must answer as the request would. The routes, the rules and the
database are real; GitHub's commits API answers as captured, and is asked nothing here."""

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from compose_api.authorization import get_caller
from compose_api.config import BuilderRoleRepository, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import lifecycle
from compose_api.environments import service as environment_service
from compose_api.registry.manifest import Manifest, RegistryEntry, load_manifest
from compose_api.simulation.models import EnvironmentVersion
from tests.api.test_builder_mash_up_versions import (  # noqa: F401
    BUILDER,
    BUILDER_ROLE,
    MASH_UPS,
    SIGNED_IN,
    _api,
    api,
    built_here,
)
from tests.environments.test_branch_commits import (
    ADMIN,
    ENTRY,
    MANIFEST_COMMIT,
    OTHERS,
    PRIVATE_ROLE,
    _body,
    _Caller,
    _flagged,
    _nothing_was_made,
)
from tests.environments.test_branch_commits import github as github
from tests.environments.test_mash_up_creation import NEEDED, fresh  # noqa: F401
from tests.fixtures.builder_fixtures import FakeBuilderGitHub

CHECK = f"{MASH_UPS}/check"
#: a commit no one has pushed: GitHub's captured answers do not know it
UNPUSHED = "7" * 40


async def _ask(app: FastAPI, path: str, body: dict[str, Any], caller: _Caller | None) -> httpx.Response:
    async def signed_in() -> _Caller | None:
        return caller

    app.dependency_overrides[get_caller] = signed_in
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.post(path, json=body)


def _private(monkeypatch: pytest.MonkeyPatch) -> None:
    """The moved entry private (its repository's role), with no flag: a builder needs none."""

    def changed(entry: RegistryEntry) -> RegistryEntry:
        update: dict[str, Any] = {"updates": None, "access_role": PRIVATE_ROLE} if entry.id == ENTRY else {}
        return entry.model_copy(update=update)

    marked = Manifest(entries=[changed(e) for e in load_manifest().entries])
    monkeypatch.setattr(environment_service, "load_manifest", lambda: marked)
    monkeypatch.setattr(lifecycle, "load_manifest", lambda: marked)


HOLDER = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("updates", "body", "caller", "status", "said"),
    [
        (None, _body(), None, 401, "sign in"),
        (None, _body(), SIGNED_IN, 403, "the environment builder role"),
        ("main", _body(branch=None), BUILDER, 422, "name the branch the commit is on"),
        (None, _body(MANIFEST_COMMIT, "main"), BUILDER, 422, "no entry moves off the manifest's commit"),
        ("private", _body(), HOLDER, 422, f"no private builder repository for {PRIVATE_ROLE}"),
        ("private", _body(), BUILDER, 422, ENTRY),
        (None, _body(), ADMIN, 422, "has no `updates` in the manifest"),
        (None, {"entries": {"no-such-entry": _body()["entries"][ENTRY]}}, BUILDER, 422, "no-such-entry"),
    ],
    ids=[
        "anonymous",
        "not a builder",
        "no branch",
        "nothing moves",
        "a private entry",
        "a private entry, without its role",
        "an administrator's unflagged entry",
        "no such entry",
    ],
)
async def test_the_check_refuses_as_the_request_would_in_its_words(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    updates: str | None,
    body: dict[str, Any],
    caller: _Caller | None,
    status: int,
    said: str,
) -> None:
    if updates == "private":
        _private(monkeypatch)
    else:
        _flagged(monkeypatch, updates)
    checked = await _ask(api, CHECK, body, caller)
    requested = await _ask(api, MASH_UPS, body, caller)
    assert (checked.status_code, checked.json()) == (requested.status_code, requested.json())
    assert checked.status_code == status and said in checked.json()["detail"]
    assert github == []  # each was refused on its face, by both
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_builder_over_the_limit_is_told_by_the_check_as_by_the_request(
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],  # noqa: F811
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, None)
    with override_settings(
        environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE, user_versions_building_max=1
    ):
        app = _api(monkeypatch)
        assert (await _ask(app, MASH_UPS, _body(), BUILDER)).status_code == 201
        checked = await _ask(app, CHECK, _body(), BUILDER)
        requested = await _ask(app, MASH_UPS, _body(), BUILDER)
    assert (checked.status_code, checked.json()) == (requested.status_code, requested.json())
    assert checked.status_code == 429
    assert len(builder_github.dispatched) == 1  # only the first


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [UNPUSHED, _body()["entries"][ENTRY]["commit"]], ids=["unpushed", "pushed"])
async def test_a_builders_commit_is_accepted_before_it_is_pushed_and_nothing_is_made(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],  # noqa: F811
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    commit: str,
) -> None:
    """A commit not yet on GitHub is checked as far as it can be: GitHub is not asked, nothing is made or started."""
    _flagged(monkeypatch, None)
    checked = await _ask(api, CHECK, _body(commit), BUILDER)
    assert checked.status_code == 200, checked.text
    assert checked.json() == {"environment": lifecycle.mash_up_name(NEEDED), "built_on": "github"}
    assert github == []
    assert builder_github.dispatched == [] and builder_github.minted == []
    assert built_here == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_an_administrators_version_would_be_built_here(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    built_here: list[EnvironmentVersion],  # noqa: F811
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, "branches")
    checked = await _ask(api, CHECK, _body(UNPUSHED), ADMIN)
    assert checked.status_code == 200, checked.text
    assert checked.json() == {"environment": lifecycle.mash_up_name(NEEDED), "built_on": "here"}
    assert github == [] and built_here == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
@pytest.mark.parametrize(("caller", "updates", "built_on"), [(BUILDER, None, "github"), (ADMIN, "branches", "here")])
async def test_what_the_check_accepts_the_request_makes_as_it_said(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    built_here: list[EnvironmentVersion],  # noqa: F811
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
    caller: _Caller,
    updates: str | None,
    built_on: str,
) -> None:
    """Its promise: a 200 is a version made, of the mash-up it named, built where it said (a builder version, with its
    run on GitHub, or an administrator's, built here), once the commit is pushed (here, as GitHub's captured answers
    know it)."""
    _flagged(monkeypatch, updates)
    checked = await _ask(api, CHECK, _body(), caller)
    assert checked.status_code == 200, checked.text
    made = await _ask(api, MASH_UPS, _body(), caller)
    assert made.status_code == 201, made.text
    version = made.json()
    assert version["environment"] == checked.json()["environment"] and checked.json()["built_on"] == built_on
    assert ("builder" in version["spec"]) == (built_on == "github")
    assert (len(builder_github.dispatched), len(built_here)) == ((1, 0) if built_on == "github" else (0, 1))


@pytest.mark.asyncio
async def test_a_private_entry_this_deployment_cannot_read_is_told_by_the_check_as_by_the_request(
    github: list[httpx.Request],
    built_here: list[EnvironmentVersion],  # noqa: F811
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An administrator's version of a private entry is built here with the deployment's GitHub App: with none, the
    request answers 503 before GitHub is asked, and so does the check (the stopgap for private entries until a private
    builder repository, docs/plan-builder-versions.md)."""
    _flagged(monkeypatch, "branches", access_role=PRIVATE_ROLE)
    admin = _Caller(subject=ADMIN.subject, roles=ADMIN.roles | {PRIVATE_ROLE})
    with override_settings(environment_admin_role="env-admin", github_app_id=""):  # no App, no builder repository
        app = _api(monkeypatch)
        checked = await _ask(app, CHECK, _body(), admin)
        requested = await _ask(app, MASH_UPS, _body(), admin)
    assert (checked.status_code, checked.json()) == (requested.status_code, requested.json())
    assert checked.status_code == 503 and "no GitHub App" in checked.json()["detail"]
    assert github == [] and built_here == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_private_entry_with_its_roles_builder_repository_is_accepted_to_build_on_github(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the check still refuses every private entry, or answers otherwise than the request would: with a
    private builder repository for its role, a holder of that role is told it would be built on GitHub."""
    _private(monkeypatch)
    role_repository = BuilderRoleRepository(
        role=PRIVATE_ROLE, repository="private-lab/compose-builder-private", repository_id="905300", owner_id="77300"
    )
    with override_settings(builder_role_repositories=[role_repository]):
        checked = await _ask(api, CHECK, _body(UNPUSHED), HOLDER)
    assert checked.status_code == 200, checked.text
    assert checked.json() == {"environment": lifecycle.mash_up_name(NEEDED), "built_on": "github"}
    assert github == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_private_entries_of_two_roles_are_refused_by_the_check_as_by_the_request(
    api: FastAPI,  # noqa: F811
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def changed(entry: RegistryEntry) -> RegistryEntry:
        roles = {ENTRY: PRIVATE_ROLE, OTHERS[0]: "other-role"}
        update: dict[str, Any] = {"updates": None} if entry.id == ENTRY else {}
        if entry.id in roles:
            update["access_role"] = roles[entry.id]
        return entry.model_copy(update=update)

    marked = Manifest(entries=[changed(e) for e in load_manifest().entries])
    monkeypatch.setattr(environment_service, "load_manifest", lambda: marked)
    monkeypatch.setattr(lifecycle, "load_manifest", lambda: marked)
    holder = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE, "other-role"})
    role_repository = BuilderRoleRepository(
        role=PRIVATE_ROLE, repository="private-lab/compose-builder-private", repository_id="905300", owner_id="77300"
    )
    with override_settings(builder_role_repositories=[role_repository]):
        checked = await _ask(api, CHECK, _body(), holder)
        requested = await _ask(api, MASH_UPS, _body(), holder)
    assert (checked.status_code, checked.json()) == (requested.status_code, requested.json())
    assert checked.status_code == 422 and "need one access role, not 2" in checked.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)
