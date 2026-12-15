"""The builder workflow's fetch (docs/plan-builder-versions.md, B5, "The builder repository and its workflow"): a
trusted job of the run this service dispatched is given its version's build files, as its record keeps them, while
the version awaits its report; any other run, a re-run, a finished version or any other token gets nothing. Against
the real app and database; only GitHub's key server is stood in for (tests/fixtures/builder_fixtures.py)."""

from typing import Any

import httpx
import pytest
from sqlalchemy.exc import MultipleResultsFound

from compose_api.api.main import app
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import VersionSource
from compose_api.environments import builder, lifecycle, pixi, source_credentials
from compose_api.environments.builder_tokens import BuilderRepository, get_builder_verifier
from compose_api.simulation.build_k8s import BUILD_GIT_MOUNT
from compose_api.simulation.models import EnvironmentVersion, VersionState
from tests.api.test_authentication import app_with_test_auth0  # noqa: F401
from tests.environments.test_mash_up_creation import NEEDED, fresh  # noqa: F401
from tests.environments.test_pixi import COMPOSITION, _registry_env
from tests.environments.test_private_sources import V2ECOLI
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.builder_fixtures import (
    REPOSITORY,
    ROLE_REPOSITORY,
    RUN,
    FakeGitHubActions,
    role_claims,
    stamp_builder_record,
)
from tests.fixtures.private_source_fixtures import TOKEN, FakeGitHub

CREATOR = "auth0|creator"
RECORDED_TOML = '[workspace]\nname = "as-dispatched"\n'
RECORDED_RUNNER = "# the runner as it was when the run was dispatched\n"
RECORDED_READ_BACK = "# the read-back as it was when the run was dispatched\n"


def _record() -> dict[str, Any]:
    """A composed version's record, as `service.create_composed` keeps it, but with files nothing in this service
    makes, so that what is served can be told from anything made at the fetch, and with an entry's run-time settings,
    which the recipe turns into variables."""
    return {
        **_registry_env().as_json(),
        "pixi_toml": RECORDED_TOML,
        "pixi_image": COMPOSITION.pixi_image,
        "runner": RECORDED_RUNNER,
        "types": ["pbsim_common.processes.Recorded"],
        "run_environment": ["/opt/recorded-engine"],
        "image_environment": {"RECORDED_VARIABLE": "set at dispatch"},
    }


async def _resolving(
    database_service: DatabaseServiceSQL,
    record: dict[str, Any] | None = None,
    runtime_contract: int = pixi.RUNTIME_CONTRACT,
) -> EnvironmentVersion:
    """A new builder version, before its dispatch: resolving, restricted to its creator, composed (as
    `service.create_composed` makes it); its record `_record()`'s."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    spec = _record() if record is None else record
    source = VersionSource(
        spec=spec, origin="registry", created_by=CREATOR, restricted_to=CREATOR, runtime_contract=runtime_contract
    )
    return await environments_db.create_resolving(name, "mash-up", source)


async def _dispatched(
    database_service: DatabaseServiceSQL,
    run_id: str = RUN,
    repository: BuilderRepository = REPOSITORY,
    record: dict[str, Any] | None = None,
) -> EnvironmentVersion:
    """A builder version as its dispatch to ``repository`` leaves it: resolving, restricted to its creator, with its
    run recorded."""
    environments_db = database_service.get_environments_db()
    version = await _resolving(database_service, record)
    html_url = f"https://github.com/{repository.name}/actions/runs/{run_id}"
    await environments_db.set_builder_run(
        version.database_id,
        builder.run_record(repository, builder.recipe_of(version), RECORDED_READ_BACK, run_id, html_url),
    )
    return version


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_the_dispatched_runs_trusted_job_is_given_its_versions_build_files(
    database_service: DatabaseServiceSQL, http_api_client: httpx.AsyncClient, github_actions: FakeGitHubActions
) -> None:
    version = await _dispatched(database_service)
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token()))
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    recipe = body["files"].pop(pixi.OCI_RECIPE)
    assert body == {
        "version": version.label,
        "pixi_image": COMPOSITION.pixi_image,
        "files": {
            pixi.TOML_FILE: RECORDED_TOML,
            pixi.RUNNER_FILE: RECORDED_RUNNER,
            builder.READ_BACK: RECORDED_READ_BACK,
        },
    }
    # the recipe the record makes: its base, and its types and run-time settings as the image's variables
    assert recipe.startswith(f"FROM {COMPOSITION.pixi_image}\n")
    for line in (
        'ENV COMPOSE_RUNNER_TYPES="pbsim_common.processes.Recorded"',
        'ENV COMPOSE_RUNNER_ENV_PREFIXES="/opt/recorded-engine"',
        'ENV RECORDED_VARIABLE="set at dispatch"',
    ):
        assert f"\n{line}\n" in recipe


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_the_recipe_and_read_back_given_are_the_ones_recorded_at_dispatch(
    database_service: DatabaseServiceSQL, http_api_client: httpx.AsyncClient, github_actions: FakeGitHubActions
) -> None:
    """A run is given the recipe and read-back its dispatch recorded, whatever this service becomes while it lasts."""
    version = await _dispatched(database_service)
    recorded = {
        **builder.run_record(
            REPOSITORY, builder.recipe_of(version), RECORDED_READ_BACK, RUN, "https://example.org/run"
        ),
        "recipe": "FROM what-was-dispatched\n",
        "read_back": "# read back as dispatched\n",
    }
    await stamp_builder_record(database_service, version.database_id, recorded)
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token()))
    files = answer.json()["files"]
    assert files[pixi.OCI_RECIPE] == "FROM what-was-dispatched\n"
    assert files[builder.READ_BACK] == "# read back as dispatched\n"


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize(
    ("claims", "state"),
    [
        ({"run_id": "13809999999"}, None),  # a run this service did not dispatch
        ({"run_attempt": "2"}, None),  # a re-run of the one it did
        ({}, VersionState.FAILED),  # its version failed (its deadline, a failure report)
        ({}, VersionState.READY),  # its version has had its report
    ],
)
async def test_no_other_run_and_no_finished_version_is_given_anything(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    claims: dict[str, Any],
    state: VersionState | None,
) -> None:
    version = await _dispatched(database_service)
    if state is not None:
        await database_service.get_environments_db().set_state(version.database_id, state)
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token(**claims)))
    assert answer.status_code == 404
    assert answer.json()["detail"] == "no builder version awaits this run"
    assert "pixi" not in answer.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize(
    "headers",
    [
        {},  # no token
        {"Authorization": "Basic dXNlcjpwYXNz"},
        "report",  # a token for the other endpoint
        "other repository",
    ],
)
async def test_any_other_caller_is_refused_without_learning_why(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    headers: dict[str, str] | str,
) -> None:
    await _dispatched(database_service)
    if headers == "report":
        headers = _bearer(github_actions.token(aud=REPOSITORY.audience_of("report")))
    elif headers == "other repository":
        headers = _bearer(github_actions.token(repository_id="874513"))
    assert isinstance(headers, dict)
    answer = await http_api_client.get("/builder/fetch", headers=headers)
    assert answer.status_code == 401
    assert answer.json() == {"detail": "Invalid authentication credentials"}
    assert answer.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_a_service_with_no_builder_repository_takes_no_builder_versions(
    database_service: DatabaseServiceSQL, http_api_client: httpx.AsyncClient, github_actions: FakeGitHubActions
) -> None:
    """The default settings name no builder repository: the route answers 404 to anyone, a valid token included."""
    await _dispatched(database_service)
    assert get_builder_verifier() is None
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token()))
    assert answer.status_code == 404
    assert answer.json()["detail"] == "this service takes no builder versions"


@pytest.mark.asyncio
async def test_a_versions_run_is_kept_beside_its_record_and_found_by_its_id(
    database_service: DatabaseServiceSQL,
) -> None:
    environments_db = database_service.get_environments_db()
    version = await _dispatched(database_service)
    found = await environments_db.builder_version_of_run(RUN)
    assert found is not None and found.database_id == version.database_id
    assert found.spec is not None and found.spec["runner"] == RECORDED_RUNNER  # the record is kept whole
    assert found.spec["builder"]["run_id"] == RUN
    assert await environments_db.builder_version_of_run("13809999999") is None
    with pytest.raises(LookupError):
        await environments_db.set_builder_run(10**9, {"run_id": "1"})


@pytest.mark.asyncio
async def test_a_run_held_by_two_versions_is_a_fault_not_an_answer(database_service: DatabaseServiceSQL) -> None:
    """A run is dispatched for one version: were its id ever kept on two, the lookup raises rather than let the
    database's row order choose whose files the run is given."""
    first = await _dispatched(database_service)
    second = await _dispatched(database_service)
    assert first.database_id != second.database_id
    with pytest.raises(MultipleResultsFound):
        await database_service.get_environments_db().builder_version_of_run(RUN)


def test_the_builder_routes_are_outside_the_published_api() -> None:
    """Only the builder workflow calls them, with GitHub's tokens: no client or CLI command offers them."""
    assert [path for path in app.openapi()["paths"] if path.startswith("/builder")] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository", "app_with_test_auth0")
async def test_a_builder_jobs_token_is_never_taken_for_a_persons_nor_a_persons_for_it(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    fake_auth0: FakeAuth0,
) -> None:
    """With sign-in configured, the business routers check every bearer token as Auth0's: the builder routes are not
    among them, so a builder job's token reaches its own check, and a person's token is refused there."""
    await _dispatched(database_service)
    assert (await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token()))).status_code == 200
    assert (await http_api_client.get("/builder/fetch", headers=_bearer(fake_auth0.token()))).status_code == 401
    assert (await http_api_client.get("/auth/me", headers=_bearer(github_actions.token()))).status_code == 401


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
@pytest.mark.parametrize(
    ("dispatched_to", "claims", "given"),
    [
        (REPOSITORY, {}, True),
        (ROLE_REPOSITORY, role_claims(), True),
        (REPOSITORY, role_claims(), False),  # a role's repository never speaks for the public one's run
        (ROLE_REPOSITORY, {}, False),  # nor the public one for a role's
        (None, {}, True),  # a run recorded before repositories were: the public one's, as only it took runs then
        (None, role_claims(), False),
    ],
)
async def test_a_run_is_given_its_files_only_by_the_repository_it_was_dispatched_to(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    dispatched_to: BuilderRepository | None,
    claims: dict[str, Any],
    given: bool,
) -> None:
    """Falsified if a run's version is found by its run's id alone: run ids are GitHub's, unique across repositories,
    but a role's repository must not take a public build's files (or the other way round) by naming its id."""
    version = await _dispatched(database_service, repository=dispatched_to or REPOSITORY)
    if dispatched_to is None:
        stored = await database_service.get_environments_db().get_version(version.database_id)
        assert stored is not None and stored.spec is not None
        record = dict(stored.spec["builder"])
        del record["repository"], record["repository_id"]
        await stamp_builder_record(database_service, version.database_id, record)
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token(**claims)))
    assert answer.status_code == (200 if given else 404), answer.text


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
async def test_a_run_of_a_repository_now_configured_for_another_role_is_given_nothing(
    database_service: DatabaseServiceSQL, http_api_client: httpx.AsyncClient, github_actions: FakeGitHubActions
) -> None:
    """Falsified if a run is matched to its repository by id alone: a repository reassigned to another role while a
    run waits would be given the first role's build files, its private code among them, for the other role's people."""
    version = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.spec is not None
    await stamp_builder_record(database_service, version.database_id, {**stored.spec["builder"], "role": "repo-other"})
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token(**role_claims())))
    assert answer.status_code == 404


#: a private entry, as a version's record keeps it (`pixi.ComposedSpec.as_json`), and a public one whose URL begins
#: with the private one's, which its gitconfig must not send to the private one's clone
NEIGHBOUR_URL = f"{V2ECOLI.url}-extras"
PRIVATE: dict[str, Any] = {
    "id": "v2ecoli",
    "access_role": "repo-v2ecoli",
    "install": {"git": V2ECOLI.url, "commit": V2ECOLI.commit},
}
NEIGHBOUR: dict[str, Any] = {"id": "v2ecoli-extras", "install": {"git": NEIGHBOUR_URL, "commit": "b" * 40}}


def _private_record() -> dict[str, Any]:
    return {**_record(), "entries": [*_record()["entries"], PRIVATE, NEIGHBOUR]}


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
async def test_a_role_run_is_given_a_token_of_its_own_that_reads_its_private_sources_alone(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    fake_github: FakeGitHub,
) -> None:
    """Falsified if a private version's run is not given what its trusted job clones its private sources with (a
    token, each source at its commit, the gitconfig its build fetches them by), if that token reads anything but those
    repositories, or reads more than their contents, or is one another build holds (the job revokes it), or if the
    recipe does not install from the clones."""
    await _dispatched(database_service, repository=ROLE_REPOSITORY, record=_private_record())
    answers = [
        await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token(**role_claims())))
        for _ in range(2)
    ]
    assert [answer.status_code for answer in answers] == [200, 409], answers[0].text
    assert answers[1].json() == {"detail": "its private sources were already given to this run"}
    private = answers[0].json()["private"]
    assert private == {
        "token": TOKEN,
        "sources": [{"url": V2ECOLI.url, "commit": V2ECOLI.commit}],
        "gitconfig": (
            f'[url "file://{BUILD_GIT_MOUNT}/0"]\n\tinsteadOf = {V2ECOLI.url}\n\tinsteadOf = {V2ECOLI.url}.git\n'
            f'[url "{NEIGHBOUR_URL}"]\n\tinsteadOf = {NEIGHBOUR_URL}\n'
            "[safe]\n\tdirectory = *\n[uploadpack]\n\tallowAnySHA1InWant = true\n"
            "[lfs]\n\tstorage = /mnt/lfs\n"
        ),
    }
    assert f"insteadOf = {NEIGHBOUR['install']['git']}" in private["gitconfig"]  # the neighbour fetched as itself
    # minted for the run's first fetch alone, never taken from (or left in) the cache another build reads
    assert fake_github.minted == [{"repositories": ["v2ecoli"], "permissions": {"contents": "read"}}]
    assert source_credentials._tokens == {}
    recipe = answers[0].json()["files"][pixi.OCI_RECIPE]
    assert f"--mount=type=bind,source={pixi.OCI_SOURCES},target={BUILD_GIT_MOUNT} " in recipe


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
@pytest.mark.parametrize("case", ["no token", "public repository", "another role"])
async def test_a_run_given_no_token_for_its_private_sources_is_given_nothing(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    fake_github: FakeGitHub,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    """Falsified if a run is given its build files without the private sources they install (its build would fail
    only later, its minutes spent), or if a run of the public builder repository, whose people the private code is
    not for, is ever given a token for it."""
    public = case == "public repository"
    fake_github.available = case != "no token"  # GitHub answers in the other cases: no token is asked for at all
    record = _private_record()
    if case == "another role":  # a source of a role other than the repository's
        record["entries"] = [*record["entries"][:-1], {**NEIGHBOUR, "access_role": "repo-other"}]
    version = await _dispatched(database_service, repository=REPOSITORY if public else ROLE_REPOSITORY, record=record)
    answer = await http_api_client.get(
        "/builder/fetch", headers=_bearer(github_actions.token(**({} if public else role_claims())))
    )
    assert answer.status_code == 503
    assert answer.json() == {"detail": "its private sources cannot be read now"}
    assert fake_github.minted == []  # GitHub, up in the public repository's case, was never asked for a token
    assert TOKEN not in answer.text and TOKEN not in caplog.text
    assert f"given no token for {version.label}'s private sources" in caplog.text
