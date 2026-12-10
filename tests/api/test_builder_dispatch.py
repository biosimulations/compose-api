"""A builder version's dispatch (docs/plan-builder-versions.md, B5, "The builder repository and its workflow"): the
service starts the builder workflow at main through the builder's own GitHub App, with a token for the builder
repository alone and `actions: write` alone, and believes only a 200 that names the run it started; the run is then
given its version's files. Anything else fails the version, saying why, without a token in what it says or logs.

GitHub's REST API is stood in for with the answers its documentation gives (rest/actions/workflows, "Create a workflow
dispatch event", API version 2026-03-10: a 200 with `workflow_run_id`, `run_url`, `html_url`). That GitHub answers so
for a real builder repository is proven live only once one exists (docs/plan-builder-versions.md, open question 1)."""

import base64
import datetime
import logging
import shlex
from typing import Any

import httpx
import pytest

from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import builder, pixi
from compose_api.simulation import build_k8s
from compose_api.simulation.models import VersionState
from tests.api.test_builder_fetch import RECORDED_TOML, _bearer, _record, _resolving
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import (
    DESCRIBE,
    DOCUMENTED,
    HTML_URL,
    NAME,
    OWNER,
    REPOSITORY,
    RUN,
    FakeBuilderGitHub,
    FakeGitHubActions,
)
from tests.fixtures.private_source_fixtures import TOKEN

DISPATCHES = f"/repos/{OWNER}/{NAME}/actions/workflows/build.yml/dispatches"


def _credentials_in(text: str, github: FakeBuilderGitHub) -> list[str]:
    """The installation token and each App JWT that ``text`` holds: an App's JWT mints tokens for every repository it
    is installed on, so neither may be written down."""
    assert github.app_jwts or not github.minted  # every token was minted with a JWT the stand-in kept
    return [credential for credential in (TOKEN, *github.app_jwts) if credential in text]


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_dispatched_versions_run_is_recorded_and_given_its_files(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    builder_github: FakeBuilderGitHub,
    github_actions: FakeGitHubActions,
    caplog: pytest.LogCaptureFixture,
) -> None:
    version = await _resolving(database_service)
    with caplog.at_level(logging.DEBUG):
        assert await builder.dispatch(database_service, version, REPOSITORY) == RUN
    assert not _credentials_in(caplog.text, builder_github)  # httpx's and httpcore's own debug lines included
    # a token for the builder repository alone, to start a workflow and nothing else
    assert builder_github.minted == [{"repositories": [NAME], "permissions": {"actions": "write"}}]
    [(path, headers, body)] = builder_github.dispatched
    assert path == DISPATCHES
    assert headers["x-github-api-version"] == "2026-03-10"
    assert body == {"ref": "main", "inputs": {"version": version.label}}  # the approved workflow's branch
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.RESOLVING  # until its run's verified report
    assert stored.spec is not None and stored.spec["builder"]["run_id"] == RUN
    assert stored.spec["builder"]["html_url"] == HTML_URL
    # the repository it was dispatched to, by id: only that repository's tokens speak for the run (`builder.awaiting`)
    assert (stored.spec["builder"]["repository"], stored.spec["builder"]["repository_id"]) == (
        REPOSITORY.name,
        "874512",
    )
    # its read-back: in the image, with the image's own Python (pixi's activation), the version named as the cluster
    # names an image it reads back, and the describe script GitHub gave carried in it
    read_back = stored.spec["builder"]["read_back"]
    assert read_back.startswith(f"{build_k8s.DESCRIBE_ENV}={base64.b64encode(DESCRIBE.encode()).decode()}\n")
    assert f"\n{shlex.join(pixi.PYTHON)} ./installed.py > installed.txt " in read_back
    assert f" --env-name {version.environment} --image {version.label} > interfaces.json " in read_back
    # the run's fetch job, with GitHub's token for it, is given the version's files
    answer = await http_api_client.get("/builder/fetch", headers=_bearer(github_actions.token()))
    assert answer.status_code == 200, answer.text
    assert answer.json()["files"][pixi.TOML_FILE] == RECORDED_TOML
    assert answer.json()["files"][builder.READ_BACK] == read_back


@pytest.mark.asyncio
async def test_a_version_that_is_not_composed_is_not_dispatched(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Its image could not be read back as a composed one is: the version fails before any run is started."""
    version = await _resolving(database_service, runtime_contract=1)
    await builder.start(database_service, version)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure == (
        f"its build could not be started: {version.label} is not composed: its image could not be read back"
    )
    assert builder_github.dispatched == [] and builder_github.minted == []


@pytest.mark.asyncio
async def test_a_version_whose_interfaces_could_not_be_read_back_is_not_dispatched(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its run is the only read-back a builder version has (B4a: it is never read back here): without the describe
    script, which `build_k8s.describe_script` gives as None when GitHub does not serve it, it would have no interfaces,
    for good. The version fails before any run is started, saying why."""

    async def unserved() -> None:
        return None

    monkeypatch.setattr(build_k8s, "describe_script", unserved)
    version = await _resolving(database_service)
    await builder.start(database_service, version)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure == (
        f"its build could not be started: {version.label}'s interfaces could not be read back: "
        f"{builder.DESCRIBE_MISSING}"
    )
    assert builder_github.dispatched == [] and builder_github.minted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "installed", "reason"),
    [
        ((204, None), True, "GitHub started the workflow without naming its run (HTTP 204)"),
        ((200, {**DOCUMENTED, "workflow_run_id": RUN}), True, "did not name the run it started"),  # a string
        ((200, {**DOCUMENTED, "workflow_run_id": True}), True, "did not name the run it started"),
        ((200, {**DOCUMENTED, "workflow_run_id": 0}), True, "did not name the run it started"),
        ((200, {k: v for k, v in DOCUMENTED.items() if k != "workflow_run_id"}), True, "did not name the run"),
        ((200, {k: v for k, v in DOCUMENTED.items() if k != "html_url"}), True, "did not name the run it started"),
        ((200, {**DOCUMENTED, "html_url": None}), True, "did not name the run it started"),
        ((200, ["not", "an", "object"]), True, "did not name the run it started"),
        ((422, {"message": "Workflow does not have 'workflow_dispatch' trigger"}), True, "did not start"),
        ((404, {"message": "Not Found"}), True, f"GitHub did not start {OWNER}/{NAME}'s workflow"),
        ((429, {"message": "slow down"}), True, "429 Too Many Requests"),  # may have got past: may have started
        ((502, {"message": "Bad Gateway"}), True, "502 Bad Gateway"),
        ((200, DOCUMENTED), False, f"GitHub gave no workflow access to {OWNER}/{{{NAME}}}"),  # App not installed
    ],
)
async def test_a_version_whose_run_is_not_known_fails_saying_why(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    caplog: pytest.LogCaptureFixture,
    answer: tuple[int, Any],
    installed: bool,
    reason: str,
) -> None:
    builder_github.answer = answer
    if not installed:
        builder_github.installed = {}
    version = await _resolving(database_service)
    with caplog.at_level(logging.DEBUG):
        await builder.start(database_service, version)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure is not None and stored.failure.startswith("its build could not be started: ")
    assert reason in stored.failure
    assert stored.spec is not None and "run_id" not in stored.spec.get("builder", {})  # no run is believed
    # sent (the App gave a token) and not refused outright, its run may have started: counted at its longest
    refused = 400 <= answer[0] < 500 and answer[0] != 429
    assert stored.spec.get("builder", {}).get("asked", "taken out") == (
        True if installed and not refused else "taken out"
    )
    # where it was sent, and when, so its run is found by its name there though the answer was lost (`adopt_runs`)
    if installed:
        record = stored.spec["builder"]
        assert (record["repository"], record["repository_id"]) == (REPOSITORY.name, REPOSITORY.repository_id)
        assert record["label"] == version.label  # the name its run is dispatched under
        asked_at = datetime.datetime.fromisoformat(record["asked_at"])
        assert abs(datetime.datetime.now(datetime.UTC) - asked_at) < datetime.timedelta(minutes=1)
    assert not _credentials_in(stored.failure, builder_github)
    assert not _credentials_in(caplog.text, builder_github)


_ID = int(REPOSITORY.repository_id)
_IDS: dict[str, Any] = {"id": _ID, "owner": {"id": int(REPOSITORY.owner_id)}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("described", "reason"),
    [
        ((200, {**_IDS, "private": True}), f"{OWNER}/{NAME} is private: no run is started in it"),
        ((200, {**_IDS, "id": _ID + 1, "private": False}), "is not the builder repository configured"),
        ((200, {**_IDS, "owner": {"id": 1}, "private": False}), "is not the builder repository configured"),
        ((200, {"id": _ID}), f"GitHub did not describe {OWNER}/{NAME}"),
        ((404, {"message": "Not Found"}), f"GitHub did not start {OWNER}/{NAME}'s workflow"),
    ],
    ids=["made private", "another repository by its name", "moved to another owner", "undescribed", "gone"],
)
async def test_a_repository_that_is_not_the_one_configured_is_given_no_run(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    described: tuple[int, Any],
    reason: str,
) -> None:
    """Falsified if a run is started before GitHub has said the repository is the one configured, by its ids and its
    visibility: the public builder repository's package is pulled anonymously, and a run elsewhere spends minutes."""
    builder_github.repositories[REPOSITORY.name] = described
    version = await _resolving(database_service)
    await builder.start(database_service, version)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure is not None and reason in stored.failure
    assert builder_github.dispatched == []


@pytest.mark.asyncio
async def test_a_service_with_no_builder_repository_dispatches_nothing(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_request(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"asked GitHub {request.url}")

    monkeypatch.setattr(builder, "transport", httpx.MockTransport(no_request))
    version = await _resolving(database_service)
    await builder.start(database_service, version)
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure == "its build could not be started: this service has no builder repository for it"


@pytest.mark.asyncio
async def test_a_run_started_but_not_recorded_fails_its_version_without_detail(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub started the run, but keeping it failed (here, the database refused the write): the run is never given
    anything, since its fetch finds no version, and the version fails at once rather than wait for a report that
    cannot come; what went wrong is logged, not put on the version."""

    async def refused(*args: Any) -> None:
        raise RuntimeError("the database refused the write")

    environments_db = database_service.get_environments_db()
    monkeypatch.setattr(type(environments_db), "set_builder_run", refused)
    version = await _resolving(database_service)
    await builder.start(database_service, version)
    assert len(builder_github.dispatched) == 1
    stored = await environments_db.get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure == "its build could not be started"
    assert "the database refused the write" in caplog.text


@pytest.mark.asyncio
async def test_a_record_no_recipe_can_be_made_from_fails_before_any_run_is_started(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """The recipe is rendered before GitHub is asked anything, so a version whose record cannot give one starts no run
    that would then find nothing to fetch."""
    record = {name: value for name, value in _record().items() if name != "pixi_image"}
    version = await _resolving(database_service, record)
    await builder.start(database_service, version)
    assert builder_github.app_jwts == [] and builder_github.dispatched == []
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None and stored.state == VersionState.FAILED
    assert stored.failure == "its build could not be started"
