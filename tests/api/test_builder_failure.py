"""A builder version whose run does not report fails, saying why, so none waits for ever holding a build's place
(docs/plan-builder-versions.md, step 2): when the run's trusted failure job says the run failed, when GitHub says the
run ended or was re-run without a report, or at a deadline. Each fails only a version still awaiting that run.
Against the real app and database; GitHub (its key server, its App's tokens, its runs) is stood in for."""

import asyncio
import datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import DateTime, func, literal, text, update

from compose_api.api import main
from compose_api.config import BuilderRoleRepository, get_settings, override_settings
from compose_api.db.database_service import DatabaseService, DatabaseServiceSQL
from compose_api.db.services.environments_db import EnvironmentsORMExecutor, ReportOutcome
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import builder, lifecycle
from compose_api.environments.builder_tokens import RUN_MINUTES, RunWord, private_minutes_since
from compose_api.simulation import images
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from tests.api.test_authentication import app_with_test_auth0  # noqa: F401
from tests.api.test_builder_fetch import _bearer, _dispatched, _record, _resolving
from tests.api.test_builder_report import _build, _report, _stored
from tests.api.test_builder_report import _token as _report_token
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import (
    APPROVED,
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
#: counting from long before any version a test makes
SINCE = datetime.datetime(2000, 1, 1, tzinfo=datetime.UTC)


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


def _run(
    status: str, conclusion: str | None = None, attempt: int = 1, head_sha: str = APPROVED
) -> tuple[int, dict[str, Any]]:
    """GitHub's answer for the run (`GET /repos/{owner}/{repo}/actions/runs/{id}`), in the fields read."""
    return 200, {
        "id": int(RUN),
        "status": status,
        "conclusion": conclusion,
        "run_attempt": attempt,
        "head_sha": head_sha,
    }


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
    # each run asked of its repository; then the role's run, ended, measured there (`measure_runs`), the public's not
    assert sorted(builder_github.asked_of) == sorted([REPOSITORY.name] + [ROLE_REPOSITORY.name] * 3)
    assert [run for run, _ in builder_github.asked][-2:] == [RUN, f"{RUN}/jobs"]
    assert builder_github.minted == [
        {"repositories": [NAME], "permissions": {"actions": "read"}},
        {"repositories": [role_name], "permissions": {"actions": "read"}},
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


def _job(started: str | None, ended: str | None, attempt: int = 1, conclusion: str = "success") -> dict[str, Any]:
    """One job of a run, as `GET .../actions/runs/{id}/jobs` lists it, in the fields read (times of 9 Dec, 10:mm:ss;
    none for a job skipped before it started)."""
    return {
        "run_attempt": attempt,
        "status": "completed" if ended or conclusion == "skipped" else "in_progress",
        "conclusion": conclusion if ended or conclusion == "skipped" else None,
        "started_at": f"2026-12-09T10:{started}Z" if started else None,
        "completed_at": f"2026-12-09T10:{ended}Z" if ended else None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("jobs", "answer", "minutes"),
    [
        ([_job("00:00", "01:00")], None, None),  # every job listed ended, but not the run: the failure job is to come
        ([_job("00:00", "01:00")], None, None),  # the run at a commit not approved: maybe without the re-run guard
        ([_job("00:00", "01:01"), _job("02:00", "02:30")], None, 3),  # 2 + 1, each rounded up
        ([_job("00:00", "01:00"), _job(None, None, conclusion="skipped")], None, 1),  # a job skipped spent none
        ([_job("00:00", "01:00"), _job("02:00", None)], None, None),  # one still runs
        ([_job("00:00", "05:00"), _job(None, None, attempt=2, conclusion="skipped")], None, 5),  # re-run: attempt 1's
        ([_job("00:00", "00:01")] * 150, None, 150),  # more jobs than a page holds
        ([], (200, {"total_count": 3, "jobs": []}), None),  # some jobs not listed
        ([], (200, {"total_count": 1, "jobs": [{"status": "completed"}]}), None),  # no times
        ([], (404, {"message": "Not Found"}), None),
    ],
    ids=[
        "run not ended",
        "not approved",
        "two jobs",
        "skipped",
        "still running",
        "re-run",
        "paged",
        "partly listed",
        "no times",
        "not found",
    ],
)
async def test_an_ended_private_runs_minutes_are_kept_as_github_bills_them(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    jobs: list[dict[str, Any]],
    answer: tuple[int, Any] | None,
    minutes: int | None,
) -> None:
    """Falsified if a private run's minutes are kept before the run as a whole ended, or from a run at a commit not
    approved (whose re-runs may spend again), or if an ended run's minutes are not kept as GitHub bills them (each job
    rounded up to the minute, every attempt's, every page's), or are kept from an answer that does not show every job
    ended: the month's count would then be wrong, too high (fewer builds than the ceiling allows) or too low (more than
    it allows). A run still running is left for a later pass without a warning; an answer that cannot be read is warned
    of."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    role = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    assert await database_service.get_environments_db().fail_builder_run(role.database_id, RUN, "it ended")
    case = request.node.callspec.id
    status = "in_progress" if case == "run not ended" else "completed"
    builder_github.runs[RUN] = _run(status, "failure", head_sha="3" * 40 if case == "not approved" else APPROVED)
    builder_github.jobs[RUN] = jobs
    if answer is not None:
        builder_github.runs[f"{RUN}/jobs"] = answer
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.measure_runs(database_service)
    stored = await _stored(database_service, role)
    assert stored.spec is not None and stored.spec["builder"].get("minutes") == minutes
    read = {"repositories": [role_name], "permissions": {"actions": "read"}}
    # its version failed: a run still going is cancelled (`_cancel`), with a token minted then
    write = {"repositories": [role_name], "permissions": {"actions": "write"}}
    assert builder_github.minted == ([read, write] if case == "run not ended" else [read])
    assert [run for run, _ in builder_github.cancelled] == ([RUN] if case == "run not ended" else [])
    assert ("could not be measured" in caplog.text) is (case in {"partly listed", "no times", "not found"})
    assert ("not approved" in caplog.text) is (case == "not approved")


@pytest.mark.asyncio
async def test_a_run_made_before_the_month_began_is_counted_while_it_may_still_spend_in_it(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Falsified if the window is not the month's start in UTC less a version's deadline and a run's longest; if a
    recorded run not yet measured stops counting (or being measured) for its age, though it may wait in GitHub's queue
    past any bound; or if a measured run, or one asked for but never recorded, counts from before the window."""
    environments_db = database_service.get_environments_db()
    now = datetime.datetime(2026, 11, 30, 22, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))  # 1 Dec, UTC
    since = private_minutes_since(now)
    month = datetime.datetime(2026, 12, 1, tzinfo=datetime.UTC)
    assert since == month - datetime.timedelta(seconds=get_settings().builder_run_deadline_seconds, minutes=RUN_MINUTES)
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    recorded = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    assert await environments_db.fail_builder_run(recorded.database_id, RUN, "it ended")
    await _made_at(database_service, recorded, since - datetime.timedelta(days=40))
    assert await environments_db.private_minutes(RUN_MINUTES, since) == RUN_MINUTES
    assert [v.database_id for v in await environments_db.builder_runs_unmeasured()] == [recorded.database_id]
    await environments_db.note_builder(recorded.database_id, minutes=7)
    await _made_at(database_service, recorded, month - datetime.timedelta(minutes=10))
    assert await environments_db.private_minutes(RUN_MINUTES, since) == 7
    assert await environments_db.private_minutes(RUN_MINUTES, month) == 0  # what the month's start alone would count
    await _made_at(database_service, recorded, since - datetime.timedelta(seconds=1))
    assert await environments_db.private_minutes(RUN_MINUTES, since) == 0
    asked = await _resolving(database_service, {**_record(), "builder": {"role": ROLE_ENTRY["role"], "asked": True}})
    await _made_at(database_service, asked, since + datetime.timedelta(seconds=1))
    assert await environments_db.private_minutes(RUN_MINUTES, since) == RUN_MINUTES
    await _made_at(database_service, asked, since - datetime.timedelta(seconds=1))
    assert await environments_db.private_minutes(RUN_MINUTES, since) == 0
    assert await environments_db.builder_runs_unmeasured() == []


async def _made_at(database_service: DatabaseServiceSQL, version: EnvironmentVersion, when: datetime.datetime) -> None:
    """Set when ``version`` was made (``when``, aware), in the database session's time zone, as `now()` sets it."""
    local = func.timezone(func.current_setting("TimeZone"), literal(when, DateTime(timezone=True)))
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            update(ORMEnvironmentVersion)
            .where(ORMEnvironmentVersion.id == version.database_id)
            .values(created_at=local)
        )


@pytest.mark.asyncio
async def test_a_public_or_awaited_run_is_not_measured(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Falsified if the public builder repository's runs (which spend no paid minutes) or a run still awaited (counted
    at its longest until it ends) are asked about their jobs."""
    public = await _dispatched(database_service, run_id="13801234560")
    assert await database_service.get_environments_db().fail_builder_run(public.database_id, "13801234560", "ended")
    await _dispatched(database_service, repository=ROLE_REPOSITORY)  # still resolving: awaited
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.measure_runs(database_service)
    assert (builder_github.minted, builder_github.asked) == ([], [])


@pytest.mark.asyncio
async def test_a_private_version_counts_its_runs_longest_from_the_moment_one_may_run(
    database_service: DatabaseServiceSQL,
) -> None:
    """Falsified if a private builder version counts no minutes while its run may yet be started or be running (made,
    asked for, or recorded: GitHub may have started it though its answer was lost), or counts them once it failed before
    any run was asked for (it spent none), or a public one counts at all."""
    environments_db = database_service.get_environments_db()
    role = ROLE_ENTRY["role"]

    async def private(**fields: Any) -> EnvironmentVersion:
        version = await _resolving(database_service, {**_record(), "builder": {"role": role, **fields}})
        return version

    made = await private()
    assert await environments_db.private_minutes(RUN_MINUTES, SINCE) == RUN_MINUTES  # made: its run is to come
    await environments_db.set_failure(made.database_id, "refused before its run was asked for")
    assert await environments_db.private_minutes(RUN_MINUTES, SINCE) == 0
    asked = await private(asked=True)
    await environments_db.set_failure(asked.database_id, "GitHub did not say which run it started")
    assert await environments_db.private_minutes(RUN_MINUTES, SINCE) == RUN_MINUTES
    await environments_db.note_builder(asked.database_id, minutes=7)
    assert await environments_db.private_minutes(RUN_MINUTES, SINCE) == 7
    await _dispatched(database_service, repository=ROLE_REPOSITORY)  # its run recorded, running
    await _dispatched(database_service, run_id="13801234560")  # the public repository's: no paid minutes
    assert await environments_db.private_minutes(RUN_MINUTES, SINCE) == 7 + RUN_MINUTES


@pytest.mark.asyncio
async def test_the_window_holds_in_the_database_sessions_own_time_zone(database_service: DatabaseServiceSQL) -> None:
    """Falsified if the window (an instant) is compared with `created_at` (the session's local time, as `now()` writes
    it) as if that time were UTC: in a session fourteen hours east, a version made just before the window would count,
    and in one west of UTC, one made just inside it would not."""
    since = datetime.datetime(2026, 11, 30, 0, 0, tzinfo=datetime.UTC)
    asked = await _resolving(database_service, {**_record(), "builder": {"role": ROLE_ENTRY["role"], "asked": True}})
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        for offset, counted in ((1, RUN_MINUTES), (-1, 0)):
            async with database_service.async_sessionmaker() as session, session.begin():
                await session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
                when = since + datetime.timedelta(seconds=offset)
                made = func.timezone(func.current_setting("TimeZone"), literal(when, DateTime(timezone=True)))
                await session.execute(
                    update(ORMEnvironmentVersion)
                    .where(ORMEnvironmentVersion.id == asked.database_id)
                    .values(created_at=made)
                )
                assert await EnvironmentsORMExecutor._private_minutes(session, RUN_MINUTES, since) == counted, (
                    zone,
                    offset,
                )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("described", "answer", "cancelled", "warned"),
    [
        (_run("in_progress"), 202, True, False),
        (_run("queued"), 202, True, False),
        (_run("in_progress"), 409, True, False),  # it ended meanwhile
        (_run("in_progress"), 500, True, True),  # tried again at the next pass
        (_run("in_progress", head_sha="3" * 40), 202, True, False),  # at a commit not approved: cancelled all the same
        (_run("completed", "cancelled"), 202, False, False),  # ended: measured, nothing to cancel
    ],
    ids=["running", "queued", "ended meanwhile", "not cancelled", "not approved", "ended"],
)
async def test_a_private_run_still_going_when_its_version_reached_its_deadline_is_cancelled(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    caplog: pytest.LogCaptureFixture,
    described: tuple[int, Any],
    answer: int,
    cancelled: bool,
    warned: bool,
) -> None:
    """Falsified if a private run still queued or running once its version failed at its deadline is not cancelled
    (it would go on spending the month's minutes, up to its longest, for a version that takes nothing from it), is
    cancelled with a token that may do more than write Actions in its repository alone, or an ended run is asked to."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    role = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    await _made_ago(database_service, role, get_settings().builder_run_deadline_seconds + 60)
    builder_github.runs[RUN] = described
    builder_github.jobs[RUN] = [_job("00:00", "01:00", conclusion="cancelled")]
    builder_github.cancel_answer = answer
    builder_github.write_token = "ghs_write"  # noqa: S105 (a fake token)
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.watch_runs(database_service)
    stored = await _stored(database_service, role)
    assert stored.state == VersionState.FAILED and stored.failure == LATE
    assert builder_github.cancelled == ([(RUN, "Bearer ghs_write")] if cancelled else [])
    write = {"repositories": [role_name], "permissions": {"actions": "write"}}
    assert (write in builder_github.minted) is cancelled
    assert builder_github.minted.count(write) <= 1
    assert ("could not be cancelled" in caplog.text) is warned
    assert stored.spec is not None and stored.spec["builder"].get("minutes") == (1 if not cancelled else None)


@pytest.mark.asyncio
async def test_a_private_run_whose_version_has_its_report_is_not_cancelled(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub
) -> None:
    """Falsified if a run still finishing after its version took its report (its last steps, after the report) is
    cancelled: the version stands on that run."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    role = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    await database_service.get_environments_db().set_failure(role.database_id, "set aside")
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            update(ORMEnvironmentVersion)
            .where(ORMEnvironmentVersion.id == role.database_id)
            .values(state=VersionState.READY.value, failure=None)
        )
    builder_github.runs[RUN] = _run("in_progress")
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.measure_runs(database_service)
    assert builder_github.cancelled == []
    assert {"repositories": [role_name], "permissions": {"actions": "write"}} not in builder_github.minted


def _listed(
    label: str, created: datetime.datetime, run_id: int = int(RUN), event: str = "workflow_dispatch"
) -> dict[str, Any]:
    """One of the workflow's runs as `GET .../actions/workflows/{file}/runs` lists it (its fields as GitHub answered
    for biosimulations/builder-spike's run on 9 Dec 2026), named by the workflow's `run-name` for ``label``."""
    return {
        "id": run_id,
        "display_title": f"build {label}",
        "event": event,
        "created_at": created.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "html_url": f"https://github.com/{ROLE_REPOSITORY.name}/actions/runs/{run_id}",
        "status": "in_progress",
    }


async def _lost(
    database_service: DatabaseServiceSQL, asked_at: datetime.datetime, label: str | None = None
) -> EnvironmentVersion:
    """A private builder version whose dispatch was sent at ``asked_at`` to the role's repository (named ``label``, by
    default its own), and failed for want of GitHub's answer, as `builder.dispatch` and `builder.start` leave it."""
    record = {
        "role": ROLE_ENTRY["role"],
        "asked": True,
        "asked_at": asked_at.isoformat(timespec="seconds"),
        "repository": ROLE_REPOSITORY.name,
        "repository_id": ROLE_REPOSITORY.repository_id,
    }
    version = await _resolving(database_service, {**_record(), "builder": record})
    await database_service.get_environments_db().note_builder(version.database_id, label=label or version.label)
    await database_service.get_environments_db().set_failure(
        version.database_id, "its build could not be started: GitHub's answer to the dispatch did not name the run"
    )
    return version


def _iso(when: datetime.datetime) -> str:
    return when.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


#: a day and a quarter: past a version's deadline (a day) and the clocks' margin, so its run is looked for a last time
PAST_DEADLINE = 25 * 60


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("asked_ago", "listed", "taken", "counted", "looked_for_again"),
    [
        (5, [("self", 1)], True, True, False),  # found: recorded, then cancelled (still going) in the same pass
        (5, [], False, True, True),  # not listed yet: still counted, looked for again
        (
            PAST_DEADLINE,
            [("self", 120)],
            True,
            True,
            False,
        ),  # GitHub made it late, hours after the dispatch: still found
        (PAST_DEADLINE, [], False, False, False),  # none started: it no longer counts
        (PAST_DEADLINE, [("other", 1)], False, False, False),  # another version's run is not its
        (PAST_DEADLINE, [("self0", 1)], False, False, False),  # nor one whose name only begins with its
        (5, [("self", -20)], False, True, True),  # a run made before it was asked is not its
        (5, [("self", 1), ("self", 2)], False, True, True),  # two named for it: none taken
        (
            PAST_DEADLINE,
            [("self", 1), ("self", 2)],
            False,
            True,
            False,
        ),  # ... and once late, counted, looked for never again
        (5, [("renamed", 1)], True, True, False),  # named as dispatched, though its environment was renamed since
        (5, [("taken", 1)], False, True, True),  # another version's recorded run is never taken as its
    ],
    ids=[
        "found",
        "not yet",
        "made late",
        "never started",
        "another's",
        "a prefix",
        "earlier",
        "two",
        "two, late",
        "renamed",
        "another's recorded",
    ],
)
async def test_a_run_whose_dispatch_answer_was_lost_is_found_by_its_name(
    database_service: DatabaseServiceSQL,
    builder_github: FakeBuilderGitHub,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    asked_ago: int,
    listed: list[tuple[str, int]],
    taken: bool,
    counted: bool,
    looked_for_again: bool,
) -> None:
    """Falsified if the run a lost dispatch answer started is not found among the role repository's dispatched runs by
    the name it was dispatched under (so it would spend minutes unmeasured and, past its version's failure,
    uncancelled), even made hours late; if a run named for another version, or with a longer name, made before the
    dispatch, one of two named alike, or one another version holds, is taken as its; if a dispatch that started
    nothing goes on counting once its version's deadline passed, or stops counting before; or if one that cannot be
    settled is looked for at every pass forever."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    builder_github.write_token = "ghs_write"  # noqa: S105 (a fake token)
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    asked_at = now - datetime.timedelta(minutes=asked_ago)
    case = request.node.callspec.id
    version = await _lost(database_service, asked_at, "mash-old@1" if case == "renamed" else None)
    if case == "another's recorded":
        await _dispatched(database_service, run_id="900", repository=ROLE_REPOSITORY)
    names = {"self": version.label, "other": "mash-other@1", "self0": f"{version.label}0", "renamed": "mash-old@1"}
    builder_github.workflow_runs = [
        _listed(names.get(whose, version.label), asked_at + datetime.timedelta(minutes=at), 900 + i)
        for i, (whose, at) in enumerate(listed)
    ]
    builder_github.runs["900"] = _run("in_progress")
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.watch_runs(database_service)
    stored = await _stored(database_service, version)
    record = (stored.spec or {})["builder"]
    assert (record.get("run_id") == "900") is taken
    assert ("900", "Bearer ghs_write") in builder_github.cancelled if taken else True
    environments_db = database_service.get_environments_db()
    counted_now = await environments_db.private_minutes(RUN_MINUTES, SINCE)
    assert counted_now >= (RUN_MINUTES if counted else 0) and (counted or counted_now == 0)
    lost = [v.database_id for v in await environments_db.builder_runs_lost()]
    assert (version.database_id in lost) is looked_for_again
    deadline = datetime.timedelta(seconds=get_settings().builder_run_deadline_seconds)
    margin = datetime.timedelta(minutes=10)
    query = builder_github.run_lists[0]
    assert (query["event"], query["created"]) == (
        "workflow_dispatch",
        f"{_iso(asked_at - margin)}..{_iso(asked_at + deadline + margin)}",
    )


@pytest.mark.asyncio
async def test_a_lost_dispatch_answers_run_is_found_past_the_first_page_and_never_read_from_a_partial_one(
    database_service: DatabaseServiceSQL, builder_github: FakeBuilderGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    """Falsified if a run past the listing's first page is not found, if a listing that holds only some of the runs is
    read as holding none (the dispatch would stop counting though its run may be among those left out), or if a public
    version's lost answer, or a record that cannot be looked for, is looked for."""
    role_owner, role_name = ROLE_REPOSITORY.name.split("/")
    builder_github.installed[role_owner] = {role_name}
    now = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    asked_at = now - datetime.timedelta(minutes=PAST_DEADLINE)
    version = await _lost(database_service, asked_at)
    builder_github.workflow_runs = [
        _listed(f"mash-other@{i}", asked_at + datetime.timedelta(minutes=1), 1000 + i) for i in range(140)
    ] + [_listed(version.label, asked_at + datetime.timedelta(minutes=2), 900)]
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.adopt_runs(database_service)
    assert ((await _stored(database_service, version)).spec or {})["builder"].get("run_id") == "900"

    partial = await _lost(database_service, asked_at)
    builder_github.runs_listed = lambda request: httpx.Response(  # type: ignore[method-assign]
        200, json={"total_count": 150, "workflow_runs": []}
    )
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.adopt_runs(database_service)
    assert ((await _stored(database_service, partial)).spec or {})["builder"].get("asked") is True
    assert "could not be looked for" in caplog.text

    environments_db = database_service.get_environments_db()
    unknown = await _resolving(database_service, {**_record(), "builder": {"role": "repo-v2ecoli", "asked": True}})
    await environments_db.note_builder(
        unknown.database_id, repository=ROLE_REPOSITORY.name, repository_id=ROLE_REPOSITORY.repository_id
    )
    await environments_db.set_failure(unknown.database_id, "lost")
    with override_settings(builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        await builder.adopt_runs(database_service)
    assert unknown.database_id not in [v.database_id for v in await environments_db.builder_runs_lost()]
    assert ((await _stored(database_service, unknown)).spec or {})["builder"]["asked"] is True  # counted still
    public = await _resolving(
        database_service, {**_record(), "builder": {"role": None, "asked": True, "asked_at": "x"}}
    )
    await environments_db.set_failure(public.database_id, "lost")
    assert public.database_id not in [v.database_id for v in await environments_db.builder_runs_lost()]
