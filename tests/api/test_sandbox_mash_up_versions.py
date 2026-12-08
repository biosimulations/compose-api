"""A builder version with a private entry, on a service that builds them in its sandbox (PRIVATE_BUILDER_ROUTE=sandbox,
docs/plan-builder-versions.md, "Private entries (step 3)"): made for a builder who holds the entry's access role,
recorded as the sandbox's, its build started there and never on GitHub; asked first, `/check` says so. Without the
role it is still no entry of theirs; an administrator's is still built here; a builder's public one is still built
on GitHub. The routes, the service's rules and the database are real; the sandbox's start is replaced, and asked
whether it was started."""

from collections.abc import Iterable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from compose_api.config import Settings, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import sandbox, source_credentials
from compose_api.simulation.models import EnvironmentVersion
from tests.api.test_builder_mash_up_versions import BUILDER, BUILDER_ROLE, _api, _post, _stored
from tests.environments.test_branch_commits import (
    ADMIN_WITH_THE_ROLE,
    PRIVATE_ROLE,
    _body,
    _Caller,
    _flagged,
    _nothing_was_made,
    _versions,
)
from tests.environments.test_branch_commits import github as github
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import FakeBuilderGitHub

CHECK = "/registry/mash-ups/versions/check"
HOLDER = _Caller(subject=BUILDER.subject, roles=BUILDER.roles | {PRIVATE_ROLE})
SANDBOX = {
    "private_builder_route": "sandbox",
    "build_backend": "k8s",
    "build_k8s_namespace": "compose-api-rke",
    "build_k8s_run_as_uid": 16997,
    "build_k8s_run_as_gid": 10000,
    "sandbox_fence_targets": "compose-api.compose-api-rke.svc:8000",
}


@pytest.fixture
def in_sandbox(monkeypatch: pytest.MonkeyPatch) -> list[EnvironmentVersion]:
    """The versions whose sandbox build was started (`sandbox.start`), which does not start."""
    started: list[EnvironmentVersion] = []

    async def start(_database_service: Any, version: EnvironmentVersion) -> None:
        started.append(version)

    monkeypatch.setattr(sandbox, "start", start)
    return started


@pytest.fixture
def minted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The repositories the service's token was asked for (`source_credentials.token_for`)."""
    asked: list[tuple[str, str]] = []

    async def token_for(sources: Iterable[source_credentials.PrivateSource], min_lifetime: int = 0) -> str:
        asked.extend(source.repository for source in sources)
        return "the-apps-token"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    return asked


@pytest.fixture
def api(
    builder_github: FakeBuilderGitHub, in_sandbox: list[EnvironmentVersion], monkeypatch: pytest.MonkeyPatch
) -> Iterator[FastAPI]:
    """The registry routes on a service with a builder repository, the builder role, and its sandbox."""
    from compose_api.environments import lifecycle

    async def nothing(*_: Any) -> None:
        raise AssertionError("an administrator's build was started for a builder's version")

    monkeypatch.setattr(lifecycle, "resolve_and_build", nothing)
    with override_settings(environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE, **SANDBOX):
        yield _api(monkeypatch)


async def _check(app: FastAPI, body: dict[str, Any], caller: _Caller) -> httpx.Response:
    from compose_api.authorization import get_caller

    async def signed_in() -> _Caller:
        return caller

    app.dependency_overrides[get_caller] = signed_in
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.post(CHECK, json=body)


@pytest.mark.asyncio
async def test_a_holders_private_entry_is_built_in_the_sandbox_never_on_github(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    in_sandbox: list[EnvironmentVersion],
    minted: list[tuple[str, str]],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, None, access_role=PRIVATE_ROLE)
    checked = await _check(api, _body(), HOLDER)
    assert checked.status_code == 200, checked.text
    assert checked.json()["built_on"] == "sandbox"
    created = await _post(api, _body(), HOLDER)
    assert created.status_code == 201, created.text
    version = await _stored(database_service, created.json()["database_id"])
    assert (version.spec or {})["builder"] == {"place": "sandbox"}
    assert sandbox.in_sandbox(version)
    assert version.restricted_to == HOLDER.subject  # its maker's alone, as any builder version
    assert [v.database_id for v in in_sandbox] == [version.database_id]
    assert builder_github.dispatched == []  # nothing of it on GitHub's runners
    assert set(minted) == {("biosimulations", "pbsim_common")}  # its commit asked of GitHub with the service's token
    assert [r.headers.get("authorization") for r in github] == ["Bearer the-apps-token"] * 2


@pytest.mark.asyncio
async def test_a_private_entry_whose_role_the_builder_lacks_is_no_entry_of_theirs(
    api: FastAPI,
    builder_github: FakeBuilderGitHub,
    in_sandbox: list[EnvironmentVersion],
    minted: list[tuple[str, str]],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, None, access_role=PRIVATE_ROLE)
    for answer in (await _check(api, _body(), BUILDER), await _post(api, _body(), BUILDER)):
        assert answer.status_code == 422, answer.text
    assert in_sandbox == [] and builder_github.dispatched == [] and minted == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_builders_public_entry_is_still_built_on_github(
    api: FastAPI,
    github: list[httpx.Request],
    builder_github: FakeBuilderGitHub,
    in_sandbox: list[EnvironmentVersion],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _flagged(monkeypatch, None)
    assert (await _check(api, _body(), HOLDER)).json()["built_on"] == "github"
    created = await _post(api, _body(), HOLDER)
    assert created.status_code == 201, created.text
    assert in_sandbox == [] and len(builder_github.dispatched) == 1


@pytest.mark.asyncio
async def test_an_administrators_private_version_is_still_built_here(
    builder_github: FakeBuilderGitHub,
    github: list[httpx.Request],
    in_sandbox: list[EnvironmentVersion],
    minted: list[tuple[str, str]],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from compose_api.environments import lifecycle

    built: list[EnvironmentVersion] = []

    async def resolve_and_build(version: EnvironmentVersion) -> None:
        built.append(version)

    monkeypatch.setattr(lifecycle, "resolve_and_build", resolve_and_build)
    _flagged(monkeypatch, "branches", access_role=PRIVATE_ROLE)
    with override_settings(environment_admin_role="env-admin", environment_builder_role=BUILDER_ROLE, **SANDBOX):
        app = _api(monkeypatch)
        assert (await _check(app, _body(), ADMIN_WITH_THE_ROLE)).json()["built_on"] == "here"
        created = await _post(app, _body(), ADMIN_WITH_THE_ROLE)
    assert created.status_code == 201, created.text
    assert [v.database_id for v in built] == [created.json()["database_id"]]
    assert in_sandbox == [] and builder_github.dispatched == []
    assert "builder" not in (await _versions(database_service))[0].spec


# --- the setting --------------------------------------------------------------------------------------------------


def _settings(**fields: Any) -> Settings:
    return Settings(**{**SANDBOX, **fields})


def test_the_sandbox_is_off_unless_a_deployment_turns_it_on() -> None:
    assert Settings().private_builder_route == "off"


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"private_builder_route": "github"}, "designed, not built"),
        ({"build_backend": "slurm"}, "BUILD_BACKEND must be k8s"),
        ({"sandbox_k8s_namespace": "compose-api-rke"}, "a namespace of its own"),
        ({"sandbox_k8s_namespace": " "}, "a namespace of its own"),
        ({"build_k8s_run_as_uid": 0}, "BUILD_K8S_RUN_AS_UID"),
        ({"sandbox_fence_targets": ""}, "needs SANDBOX_FENCE_TARGETS"),
        ({"sandbox_fence_targets": "compose-api:8000,cfs15"}, "host:port"),
        ({"sandbox_fence_targets": "a:1;curl x:2"}, "host:port"),
        ({"sandbox_run_as_uid": 0}, "never the service user's"),
        ({"sandbox_run_as_uid": 16997}, "never the service user's"),
        ({"sandbox_run_as_gid": 10000}, "never the service user's"),
    ],
    ids=[
        "github",
        "slurm",
        "same namespace",
        "no namespace",
        "root",
        "no targets",
        "a target with no port",
        "shell",
        "sandbox as root",
        "sandbox as the service user",
        "sandbox in the service group",
    ],
)
def test_a_sandbox_that_could_not_build_or_could_build_unfenced_fails_at_startup(
    fields: dict[str, Any], said: str
) -> None:
    with pytest.raises(ValueError, match=said):
        _settings(**fields)


def test_a_whole_sandbox_setting_is_taken() -> None:
    settings = _settings(sandbox_fence_targets="compose-api.compose-api-rke.svc:8000, cfs15.cam.uchc.edu:2049")
    assert settings.private_builder_route == "sandbox"
