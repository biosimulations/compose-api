"""A builder version whose run does not report fails, saying why, so none waits for ever holding a build's place
(docs/plan-builder-versions.md, step 2): when the run's trusted failure job says the run failed, when GitHub says the
run ended or was re-run without a report, or at a deadline. Each fails only a version still awaiting that run.
Against the real app and database; GitHub (its key server, its App's tokens, its runs) is stood in for."""

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import func, update

from compose_api.api import main
from compose_api.config import BuilderRoleRepository, override_settings
from compose_api.db.database_service import DatabaseService, DatabaseServiceSQL
from compose_api.db.services.environments_db import EnvironmentsORMExecutor, ReportOutcome
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import builder, lifecycle
from compose_api.environments.builder_tokens import RunWord
from compose_api.simulation import images
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from tests.api.test_authentication import app_with_test_auth0  # noqa: F401
from tests.api.test_builder_fetch import _bearer, _dispatched, _record, _resolving
from tests.api.test_builder_report import _build, _report, _stored
from tests.api.test_builder_report import _token as _report_token
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import (
    HTML_URL,
    NAME,
    REPOSITORY,
    ROLE_ENTRY,
    ROLE_REPOSITORY,
    RUN,
    FakeBuilderGitHub,
    FakeGitHubActions,
)
from tests.fixtures.private_source_fixtures import TOKEN

FAILED_ON_GITHUB = f"its build failed on GitHub: {HTML_URL}"
#: the deadline as the settings hold it by default, in a version's failure
LATE = "its build did not report within 24 hours"


def _failure_token(github_actions: FakeGitHubActions, **claims: Any) -> dict[str, str]:
    return _bearer(github_actions.token(aud=REPOSITORY.audience_of("failure"), **claims))


async def _made_ago(database_service: DatabaseServiceSQL, version: EnvironmentVersion, seconds: int) -> None:
    """Move the version's making ``seconds`` into the past, by the database's own clock, as the deadline reads it."""
    async with database_service.async_sessionmaker() as session, session.begin():
        made = func.localtimestamp() - func.make_interval(0, 0, 0, 0, 0, 0, seconds)
        await session.execute(
            update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version.database_id).values(created_at=made)
        )


# --- the run's failure job -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_the_runs_failure_job_fails_its_version_naming_the_runs_page(
    database_service: DatabaseServiceSQL, http_api_client: httpx.AsyncClient, github_actions: FakeGitHubActions
) -> None:
    """Nothing the run sends is read: a body is ignored, and the failure names only the page GitHub gave the run."""
    version = await _dispatched(database_service)
    answer = await http_api_client.post(
        "/builder/failure", headers=_failure_token(github_actions), content=b'{"why": "something-sent"}'
    )
    assert answer.status_code == 202, answer.text
    assert answer.json() == {"version": version.label, "state": "failed"}
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image) == (VersionState.FAILED, FAILED_ON_GITHUB, None)
    again = await http_api_client.post("/builder/failure", headers=_failure_token(github_actions))
    assert again.status_code == 404 and again.json()["detail"] == "no builder version awaits this run"
    late_report = await http_api_client.post("/builder/report", headers=_report_token(github_actions), json=_report())
    assert late_report.status_code == 404
    assert (await _stored(database_service, version)).failure == FAILED_ON_GITHUB


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize(
    ("claims", "state"),
    [
        ({"run_id": "13809999999"}, None),  # a run this service did not dispatch
        ({"run_attempt": "2"}, None),  # a re-run of the one it did
        ({}, VersionState.FAILED),  # its version failed
        ({}, VersionState.READY),  # its version has had its report
    ],
)
async def test_no_other_run_and_no_finished_version_is_failed(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    claims: dict[str, Any],
    state: VersionState | None,
) -> None:
    version = await _dispatched(database_service)
    if state is not None:
        await database_service.get_environments_db().set_state(version.database_id, state)
    answer = await http_api_client.post("/builder/failure", headers=_failure_token(github_actions, **claims))
    assert answer.status_code == 404
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure) == (state or VersionState.RESOLVING, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_taken_report_is_not_failed_by_its_runs_failure_job(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """A run whose publish job reported and a later job failed: its version keeps the image its report gave it."""
    version = await _dispatched(database_service)
    taken = await http_api_client.post("/builder/report", headers=_report_token(github_actions), json=_report())
    assert taken.status_code == 202, taken.text
    answer = await http_api_client.post("/builder/failure", headers=_failure_token(github_actions))
    assert answer.status_code == 404
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, len(pulls)) == (VersionState.BUILDING, None, 1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_report_taken_as_the_failure_job_reports_is_kept(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run's report is taken between its version being found and its failing: failing takes only a version still
    awaiting the run, so the version keeps its image, and the failure job is told none awaits it."""
    version = await _dispatched(database_service)
    build = await _build(database_service)
    finds = builder.awaiting

    async def then_reported(found_in: DatabaseService, word: RunWord) -> EnvironmentVersion | None:
        found = await finds(found_in, word)
        outcome, _ = await found_in.get_environments_db().take_builder_report(version.database_id, RUN, build)
        assert outcome == ReportOutcome.TAKEN
        return found

    monkeypatch.setattr(builder, "awaiting", then_reported)
    answer = await http_api_client.post("/builder/failure", headers=_failure_token(github_actions))
    assert answer.status_code == 404
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image) == (VersionState.BUILDING, None, build.image)


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize("token", ["none", "fetch", "report", "other repository"])
async def test_any_other_caller_is_refused_and_fails_nothing(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    token: str,
) -> None:
    version = await _dispatched(database_service)
    headers = {
        "none": {},
        "fetch": _bearer(github_actions.token()),
        "report": _report_token(github_actions),
        "other repository": _failure_token(github_actions, repository_id="874513"),
    }[token]
    answer = await http_api_client.post("/builder/failure", headers=headers)
    assert answer.status_code == 401
    assert answer.json() == {"detail": "Invalid authentication credentials"}
    assert (await _stored(database_service, version)).state == VersionState.RESOLVING


# --- GitHub's word on the run ----------------------------------------------------------------------------------------


def _run(status: str, conclusion: str | None = None, attempt: int = 1) -> tuple[int, dict[str, Any]]:
    """GitHub's answer for the run (`GET /repos/{owner}/{repo}/actions/runs/{id}`), in the fields read."""
    return 200, {"id": int(RUN), "status": status, "conclusion": conclusion, "run_attempt": attempt}


ENDED = "its build's run on GitHub ended ({}) without a report: " + HTML_URL
RERUN = f"its build was re-run on GitHub, and only a run's first attempt is taken: {HTML_URL}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("described", "failure"),
    [
        (_run("completed", "failure"), ENDED.format("failure")),
        (_run("completed", "cancelled"), ENDED.format("cancelled")),
        (_run("completed", "timed_out"), ENDED.format("timed_out")),
        (_run("completed", "success"), ENDED.format("success")),  # ended well, and never reported
        (_run("completed", "startup_failure"), ENDED.format("startup_failure")),  # its workflow could not start
        (_run("completed", "something-sent"), ENDED.format("ended")),  # a word GitHub does not list is not said
        (_run("completed", None), ENDED.format("ended")),
        (_run("queued", attempt=2), RERUN),
        (_run("completed", "success", attempt=3), RERUN),
        (_run("in_progress"), None),
        (_run("queued"), None),
        (_run("waiting"), None),
        ((200, {"id": int(RUN), "status": "completed", "run_attempt": "2"}), ENDED.format("ended")),
        ((200, {"id": int(RUN), "run_attempt": 1}), None),
        ((200, ["completed"]), None),
        ((200, b"not json"), None),
        ((404, {"message": "Not Found"}), None),
        ((500, {"message": "Server Error"}), None),
        ((503, {"status": "completed", "conclusion": "failure", "run_attempt": 2}), None),  # an error, whatever it says
    ],
)
async def test_a_version_fails_once_github_says_its_run_ended_or_was_re_run_without_a_report(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    described: tuple[int, Any],
    failure: str | None,
) -> None:
    """GitHub is asked with the builder App's token for the builder repository alone, `actions: read` alone. An answer
    that is not GitHub's word that the run ended leaves the version to the next pass, and to the deadline."""
    version = await _dispatched(database_service)
    builder_github.runs[RUN] = described
    await builder.watch_runs(database_service)
    assert builder_github.minted == [{"repositories": [NAME], "permissions": {"actions": "read"}}]
    [(asked, headers)] = builder_github.asked
    assert (asked, headers["authorization"], headers["x-github-api-version"]) == (
        RUN,
        f"Bearer {TOKEN}",
        builder.DISPATCH_API_VERSION,
    )
    stored = await _stored(database_service, version)
    if failure is None:
        assert (stored.state, stored.failure) == (VersionState.RESOLVING, None)
    else:
        assert (stored.state, stored.failure) == (VersionState.FAILED, failure)


@pytest.mark.asyncio
async def test_a_run_github_does_not_say_about_leaves_the_others_asked(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Asked oldest first: a run GitHub no longer has (404), then one that ended. The first waits for its deadline, and
    the second fails."""
    unknown = await _dispatched(database_service, run_id="13801234560")
    ended = await _dispatched(database_service)
    builder_github.runs.update({"13801234560": (404, {"message": "Not Found"}), RUN: _run("completed", "failure")})
    await builder.watch_runs(database_service)
    assert [asked for asked, _ in builder_github.asked] == ["13801234560", RUN]
    states = [((v := await _stored(database_service, version)).state, v.failure) for version in (unknown, ended)]
    assert states == [(VersionState.RESOLVING, None), (VersionState.FAILED, ENDED.format("failure"))]


@pytest.mark.asyncio
async def test_no_version_awaiting_asks_github_nothing(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """A version not dispatched (no run recorded), as an in-cluster version resolving is, is not asked after."""
    version = await _resolving(database_service)
    await builder.watch_runs(database_service)
    assert (builder_github.minted, builder_github.asked) == ([], [])
    assert (await _stored(database_service, version)).state == VersionState.RESOLVING


@pytest.mark.asyncio
async def test_a_github_app_that_gives_no_token_fails_nothing(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    version = await _dispatched(database_service)
    builder_github.runs[RUN] = _run("completed", "failure")
    builder_github.available = False
    await builder.watch_runs(database_service)
    assert builder_github.asked == []
    assert (await _stored(database_service, version)).state == VersionState.RESOLVING


@pytest.mark.asyncio
async def test_a_report_taken_while_github_is_asked_is_kept(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ended because it reported: its report is taken between the versions being listed and GitHub's answer.
    Failing takes only a version still awaiting the run, so the version keeps its image."""
    version = await _dispatched(database_service)
    builder_github.runs[RUN] = _run("completed", "success")
    lists = EnvironmentsORMExecutor.builder_versions_awaiting
    build = await _build(database_service)

    async def then_reported(self: EnvironmentsORMExecutor) -> list[EnvironmentVersion]:
        listed = await lists(self)
        outcome, _ = await self.take_builder_report(version.database_id, RUN, build)
        assert outcome == ReportOutcome.TAKEN
        return listed

    monkeypatch.setattr(EnvironmentsORMExecutor, "builder_versions_awaiting", then_reported)
    await builder.watch_runs(database_service)
    assert [asked for asked, _ in builder_github.asked] == [RUN]
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image) == (VersionState.BUILDING, None, build.image)


# --- the deadline ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_builder_version_not_reported_by_the_deadline_fails_without_asking_github(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """At the deadline, whatever GitHub would say, and whether its run was recorded or not (a dispatch cut short): a
    builder version is one with a `builder` record. Younger versions wait, and so do versions with no such record (an
    in-cluster version resolving; and, until builder versions are made with the record, one not yet dispatched) or
    whose report was taken."""
    late = await _dispatched(database_service)
    await _made_ago(database_service, late, 24 * 3600 + 60)
    never_dispatched = await _resolving(database_service, {**_record(), "builder": {}})
    await _made_ago(database_service, never_dispatched, 24 * 3600 + 60)
    young = await _dispatched(database_service, run_id="13801234568")
    await _made_ago(database_service, young, 24 * 3600 - 60)
    no_record = await _resolving(database_service)
    await _made_ago(database_service, no_record, 48 * 3600)
    reported = await _dispatched(database_service, run_id="13801234569")
    outcome, _ = await database_service.get_environments_db().take_builder_report(
        reported.database_id, "13801234569", await _build(database_service)
    )
    assert outcome == ReportOutcome.TAKEN
    await _made_ago(database_service, reported, 48 * 3600)
    builder_github.runs.update({"13801234568": _run("in_progress")})
    await builder.watch_runs(database_service)
    assert [asked for asked, _ in builder_github.asked] == ["13801234568"]  # the late one is not asked after
    versions = (late, never_dispatched, young, no_record)
    states = [(v.state, v.failure) for v in [await _stored(database_service, v) for v in versions]]
    assert states == [
        (VersionState.FAILED, LATE),
        (VersionState.FAILED, LATE),
        (VersionState.RESOLVING, None),
        (VersionState.RESOLVING, None),
    ]
    assert (await _stored(database_service, reported)).state == VersionState.BUILDING


@pytest.mark.asyncio
async def test_the_deadline_holds_with_no_builder_repository_configured(database_service: DatabaseServiceSQL) -> None:
    """A builder version left awaiting when the builder is turned off still fails at its deadline, as set."""
    version = await _dispatched(database_service)
    await _made_ago(database_service, version, 3 * 3600)
    with override_settings(builder_run_deadline_seconds=2 * 3600):
        await builder.watch_runs(database_service)
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure) == (VersionState.FAILED, "its build did not report within 2 hours")


@pytest.mark.asyncio
async def test_the_watch_goes_on_after_a_pass_that_fails(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[int] = []

    async def watch(_database_service: DatabaseServiceSQL) -> None:
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("the first pass fails")

    monkeypatch.setattr(lifecycle, "watch_builder_versions", watch)
    watching = asyncio.create_task(lifecycle.watch_builder_versions_periodically(database_service, 0.01))
    try:
        async with asyncio.timeout(5):
            while len(passes) < 3:
                await asyncio.sleep(0.01)
    finally:
        watching.cancel()
    assert passes[:3] == [0, 1, 2]


@pytest.mark.asyncio
async def test_the_app_watches_from_its_start_until_it_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's lifespan starts the watch, which passes at once, not an interval later, and stops it. The services
    the lifespan also starts and stops (the cluster's, the job monitor, the image verification) are stood in for."""

    class JobMonitor:
        async def start_polling(self, interval_seconds: int) -> None: ...

        async def close(self) -> None: ...

    class Databases:
        def get_simulator_db(self) -> None: ...

    async def nothing(*_args: Any) -> None: ...

    databases = Databases()
    passes: list[object] = []
    stopped = asyncio.Event()

    async def watch(database_service: object) -> None:
        passes.append(database_service)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setattr(main, "init_standalone", nothing)
    monkeypatch.setattr(main, "shutdown_standalone", nothing)
    monkeypatch.setattr(main, "get_job_monitor", JobMonitor)
    monkeypatch.setattr(main, "get_submission_worker", lambda: None)
    monkeypatch.setattr(main, "get_required_database_service", lambda: databases)
    monkeypatch.setattr(images, "verify_images_periodically", nothing)
    monkeypatch.setattr(lifecycle, "watch_builder_versions", watch)
    async with asyncio.timeout(5):
        async with main.lifespan(main.app):
            while not passes:
                await asyncio.sleep(0.01)
            assert not stopped.is_set()
        await stopped.wait()
    assert passes == [databases]


@pytest.mark.asyncio
async def test_the_app_stops_the_pulls_it_resumed_before_closing_its_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """At shutdown the watch ends, then the pulls it resumed, and only then the job monitor and the services they
    use: a pull that outlived them would fail its version for want of them (a pull cut short is resumed at the next
    start)."""
    ended: list[str] = []

    async def ends_as(what: str, delay: float) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(delay)  # its own clean-up, after which it has ended
            ended.append(what)
            raise

    class JobMonitor:
        async def start_polling(self, interval_seconds: int) -> None: ...

        async def close(self) -> None:
            ended.append("job monitor")

    class Databases:
        def get_simulator_db(self) -> None: ...

    async def nothing(*_args: Any) -> None: ...

    async def services_closed() -> None:
        ended.append("services")

    async def watch(_database_service: object) -> None:
        pull = asyncio.create_task(ends_as("resumed pull", 0.05))
        lifecycle._resumed.add(pull)
        pull.add_done_callback(lifecycle._resumed.discard)
        await ends_as("watch", 0.2)

    monkeypatch.setattr(main, "init_standalone", nothing)
    monkeypatch.setattr(main, "shutdown_standalone", services_closed)
    monkeypatch.setattr(main, "get_job_monitor", JobMonitor)
    monkeypatch.setattr(main, "get_submission_worker", lambda: None)
    monkeypatch.setattr(main, "get_required_database_service", Databases)
    monkeypatch.setattr(images, "verify_images_periodically", nothing)
    monkeypatch.setattr(lifecycle, "watch_builder_versions", watch)
    async with asyncio.timeout(5):
        async with main.lifespan(main.app):
            while not lifecycle._resumed:
                await asyncio.sleep(0.01)
    assert ended == ["watch", "resumed pull", "job monitor", "services"]
    assert not lifecycle._resumed


@pytest.mark.asyncio
async def test_each_run_is_asked_of_the_repository_it_was_dispatched_to(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Falsified if every run is asked of the public repository: a role's run is not there (GitHub would answer 404, so
    it would wait for its deadline), and the public repository's token would be used for a role's. Each repository is
    asked with a token for it alone; a run whose repository is no longer configured is left to its deadline."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    public = await _dispatched(database_service, run_id="13801234560")
    role = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    builder_github.runs.update({"13801234560": _run("completed", "failure"), RUN: _run("completed", "failure")})
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.watch_runs(database_service)
    assert sorted(builder_github.asked_of) == sorted([REPOSITORY.name, ROLE_REPOSITORY.name])
    assert builder_github.minted == [
        {"repositories": [NAME], "permissions": {"actions": "read"}},
        {"repositories": [role_name], "permissions": {"actions": "read"}},
    ]
    assert [(await _stored(database_service, v)).state for v in (public, role)] == [VersionState.FAILED] * 2


@pytest.mark.asyncio
async def test_a_run_of_a_repository_no_longer_configured_waits_for_its_deadline(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    role = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    builder_github.runs[RUN] = _run("completed", "failure")
    await builder.watch_runs(database_service)  # `builder_role_repositories` empty: the role's repository is not one
    assert (builder_github.minted, builder_github.asked) == ([], [])
    assert (await _stored(database_service, role)).state == VersionState.RESOLVING
