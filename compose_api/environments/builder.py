"""A builder version's run of the builder workflow (docs/plan-builder-versions.md, B3-B5): what the service keeps of the
run it dispatched, and what that run's trusted jobs are given.

A builder version stays `resolving` from its creation until its run's verified report: it is not runnable
(`versions.RUNNABLE`), it is counted among the builds under way, and it is never built in this cluster, since a build
needs the simulator only its report gives it.
"""

import asyncio
import base64
import datetime
import json
import logging
import math
import posixpath
import re
import shlex
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService
from compose_api.db.services.environments_db import BuilderBuild, ReportOutcome
from compose_api.environments import pixi, source_credentials
from compose_api.environments.builder_tokens import DISPATCH, MAIN, BuilderRepository, RunWord
from compose_api.environments.github_app import GITHUB_API, GitHubApp, GitHubAppError
from compose_api.environments.source_credentials import PrivateSource, SourceCredentialsError
from compose_api.simulation import builds
from compose_api.simulation.build_k8s import (
    BUILD_GIT_MOUNT,
    DESCRIBE_ENV,
    INSPECTIONS,
    Inspection,
    gitconfig_for,
    inspection_of,
    readings_script,
)
from compose_api.simulation.containerization import ContainerizationFileRepr
from compose_api.simulation.hpc_utils import get_singularity_hash
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from compose_api.simulation.prebuilt import artifact_definition, prebuilt_definition

if TYPE_CHECKING:
    from compose_api.environments.contents import Readings

logger = logging.getLogger(__name__)

#: a dispatched run's first attempt: github.run_attempt "begins at 1 for the workflow run's first attempt, and
#: increments with each re-run" (docs.github.com, actions/reference/workflows-and-actions/contexts). A re-run, which
#: the service did not ask for, is given nothing.
FIRST_ATTEMPT = "1"
#: the REST API version whose dispatch answers 200 naming the run it started (docs.github.com, rest/actions/workflows,
#: "Create a workflow dispatch event"); under 2022-11-28 it answers 204, naming none, unless asked to. GitHub's most
#: recent version on 2026-12-04, when GitHub was seen to accept it.
DISPATCH_API_VERSION = "2026-03-10"
# What requests to GitHub go through when set: the test seam, as `source_credentials.transport` is.
transport: httpx.AsyncBaseTransport | None = None


def _github(token: str) -> httpx.AsyncClient:
    """A client of GitHub's REST API with the builder App's installation ``token``, at the pinned API version."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": DISPATCH_API_VERSION,
    }
    return httpx.AsyncClient(base_url=GITHUB_API, headers=headers, timeout=30, transport=transport)


class BuilderDispatchError(Exception):
    """The builder workflow was not started, or GitHub did not name the run it started; never a token or a key."""


class NotItsRunError(BuilderDispatchError):
    """A run was started, but the version has one already or no longer awaits one: the version is left as it is."""


#: the script a run's build job reads back the image it built with (`read_back_of`)
READ_BACK = "read_back.sh"
#: why a version whose image could not be read back whole is not dispatched (`build_k8s.describe_script` gave None)
DESCRIBE_MISSING = "the describe script could not be fetched from GitHub; make the version again"


class BuilderSource(BaseModel):
    """A private repository the version installs, at the commit it is pinned to."""

    url: str = Field(description="The repository, as its entry gives it")
    commit: str = Field(description="The commit to fetch, by its id")


class BuilderPrivateSources(BaseModel):
    """What a run's trusted fetch job clones a version's private sources with (docs/plan-builder-versions.md, "Private
    sources"): a token minted for this fetch alone, that reads them and nothing else, which the job revokes
    once it has cloned; and the gitconfig its build fetches them from their clones by."""

    token: str = Field(description="Reads exactly the sources, for an hour at most; revoked by the job once cloned")
    sources: list[BuilderSource] = Field(description="Each cloned, the i-th as the i-th clone")
    gitconfig: str = Field(description="Fetches each source from its clone, for the lock and the install")


class BuilderBundle(BaseModel):
    """What a run's trusted jobs build from: the image's build context, all but the lock, which the build makes, and
    how to read back the image it builds."""

    version: str = Field(description="The version the run builds, as `environment@number`")
    pixi_image: str = Field(description="The image the recipe starts from, whose pixi locks the workspace")
    files: dict[str, str] = Field(
        description=f"By name: {pixi.TOML_FILE}, {pixi.RUNNER_FILE}, {pixi.OCI_RECIPE}, {READ_BACK}"
    )
    private: BuilderPrivateSources | None = Field(default=None, description="Its private sources; none if it has none")


def recipe_of(version: EnvironmentVersion) -> str:
    """The recipe a version's run builds, rendered from the version's own record, before the run is started."""
    spec = version.spec or {}
    return pixi.oci_recipe_of(
        spec["pixi_toml"],
        list(spec.get("types", [])),
        spec["pixi_image"],
        list(spec.get("run_environment", [])),
        dict(spec.get("image_environment", {})),
        BUILD_GIT_MOUNT if _private_sources_of(version) else None,
    )


def _private_sources_of(version: EnvironmentVersion) -> tuple[PrivateSource, ...]:
    return source_credentials.private_sources((version.spec or {}).get("entries") or [])


class SourcesFetchedError(Exception):
    """The run's fetch was already given a token for its version's private sources: it is given no other."""


async def private_sources_of(
    database_service: DatabaseService, version: EnvironmentVersion
) -> BuilderPrivateSources | None:
    """What a dispatched version's run clones its private sources with, with a token minted now, for this alone (never
    a cached one: the run revokes it), and for the run's first fetch alone (`SourcesFetchedError` after); None for a
    version with none. `SourceCredentialsError` when no token can be had, or for a version whose private sources are
    not all of the role whose builder repository it was dispatched to (the public one's runs are given none)."""
    sources = _private_sources_of(version)
    if not sources:
        return None
    role = (version.spec or {})["builder"].get("role")
    roles = {e.get("access_role") for e in (version.spec or {}).get("entries") or [] if e.get("access_role")}
    if role is None or roles != {role}:
        raise SourceCredentialsError("its private sources are not of the role whose builder repository runs it")
    if not await database_service.get_environments_db().claim_builder_fetch(version.database_id):
        raise SourcesFetchedError
    urls = [
        str(e["install"]["git"])
        for e in (version.spec or {}).get("entries") or []
        if (e.get("install") or {}).get("git")
    ]
    return BuilderPrivateSources(
        token=await source_credentials.fresh_token_for(sources),
        sources=[BuilderSource(url=source.url, commit=source.commit) for source in sources],
        gitconfig=gitconfig_for(sources, urls),
    )


def read_back_of(inspection: Inspection) -> str:
    """How a version's run reads back the image it built (docs/plan-builder-versions.md, B3): the readings this
    cluster takes of an image it built (`build_k8s.inspect_script`), run in the image, with its own Python, by the
    run's build job, in the folder it then collects each of `INSPECTIONS` from. The describe script is in it, as the
    cluster's Job carries it in its environment, and only it: with none (it could not be fetched), the interfaces are
    not read, whatever the job's environment holds."""
    script = inspection.describe_script
    describe = base64.b64encode(script.encode()).decode() if script else ""
    readings = readings_script(inspection, run=shlex.join(inspection.python), scripts=".", out="")
    return f"{DESCRIBE_ENV}={shlex.quote(describe)}\n{readings}"


def run_record(
    repository: BuilderRepository, recipe: str, read_back: str, run_id: str, html_url: str
) -> dict[str, Any]:
    """What a dispatched version keeps of its run, as its spec's `builder`: the run, the builder repository it was
    dispatched to (`dispatched_to`), and the recipe it builds (`recipe_of`) and how it reads back its image
    (`read_back_of`), rendered once, so the run's jobs are given the same files whatever this service becomes while
    the run lasts."""
    return {
        "repository": repository.name,
        "repository_id": repository.repository_id,
        "role": repository.role,
        "run_id": run_id,
        "html_url": html_url,
        "recipe": recipe,
        "read_back": read_back,
    }


def dispatched_to(version: EnvironmentVersion, repositories: tuple[BuilderRepository, ...]) -> BuilderRepository | None:
    """Which of ``repositories`` a dispatched version's run is in: the one of the id and role its record keeps, or the
    public one for a record kept before builder repositories were recorded (only the public one took runs then). None
    for a repository not among them: one no longer configured, or now configured for another role, whose people the
    run's files are not for."""
    record = (version.spec or {})["builder"]
    if "repository_id" not in record:
        return next((repository for repository in repositories if repository.role is None), None)
    for repository in repositories:
        if (repository.repository_id, repository.role) == (record["repository_id"], record.get("role")):
            return repository
    return None


async def awaiting(database_service: DatabaseService, word: RunWord) -> EnvironmentVersion | None:
    """The version the run was dispatched for, while it awaits the run's report; None for a run this service did not
    dispatch, a re-run of one it did, a run whose version has had its report or failed, or a run of another builder
    repository than the one it was dispatched to (`dispatched_to`): a role's repository never speaks for another's run,
    nor for the public one's."""
    version = await database_service.get_environments_db().builder_version_of_run(word.run_id)
    if version is None or version.state != VersionState.RESOLVING or word.run_attempt != FIRST_ATTEMPT:
        return None
    if dispatched_to(version, (word.repository,)) is None:
        return None
    return version


def bundle_of(version: EnvironmentVersion) -> BuilderBundle:
    """The files of a dispatched version's run, as its record keeps them."""
    recorded = version.spec or {}
    files = {
        pixi.TOML_FILE: recorded["pixi_toml"],
        pixi.RUNNER_FILE: recorded["runner"],
        pixi.OCI_RECIPE: recorded["builder"]["recipe"],
        READ_BACK: recorded["builder"]["read_back"],
    }
    return BuilderBundle(version=version.label, pixi_image=recorded["pixi_image"], files=files)


async def from_builder(database_service: DatabaseService, version: EnvironmentVersion) -> bool:
    """Whether the version's code is a builder's, which this cluster runs only in a run: the version is a builder
    version (its record as stored now, not as ``version`` was read), or its image is one a builder version holds.
    Its read-back and its uv form are its run's, never this cluster's Jobs (docs/plan-builder-versions.md, B4a). A
    version no longer stored, or whose simulator is not, counts as one: there is nothing to read of it."""
    environments_db = database_service.get_environments_db()
    stored = await environments_db.get_version(version.database_id)
    if stored is None or "builder" in (stored.spec or {}):
        return True
    if stored.simulator_id is None:
        return False
    simulator = await database_service.get_simulator_db().get_simulator(stored.simulator_id)
    return simulator is None or await environments_db.held_by_builder_version(simulator.container_def_hash)


async def dispatch(
    database_service: DatabaseService, version: EnvironmentVersion, repository: BuilderRepository | None
) -> str:
    """Start the builder workflow at main of ``repository`` for ``version`` and record the run it started
    (`run_record`); the run's id. The token is the builder App's, for that repository alone, with `actions: write`
    alone. A version that has a run already, or no longer awaits one, is given none (`NotItsRunError`): asked first, so
    no run is started for it, and again as the run is recorded, so of two dispatches at once only the first's run is
    its."""
    settings = get_settings()
    if repository is None:
        raise BuilderDispatchError("this service has no builder repository for it")
    stored = await database_service.get_environments_db().get_version(version.database_id)
    if stored is None or stored.state != VersionState.RESOLVING or "run_id" in (stored.spec or {}).get("builder", {}):
        raise NotItsRunError(f"{version.label} has a run already, or is no longer resolving: no run is started")
    recipe = recipe_of(version)  # a record it cannot be made from fails the version before any run is started
    inspection = await inspection_of(version)
    if inspection is None:  # a builder version is composed (`service.create_composed`)
        raise BuilderDispatchError(f"{version.label} is not composed: its image could not be read back")
    if inspection.roots and inspection.describe_script is None:  # its run's read-back is its only one (B4a)
        raise BuilderDispatchError(f"{version.label}'s interfaces could not be read back: {DESCRIBE_MISSING}")
    read_back = read_back_of(inspection)
    owner, name = repository.name.split("/")
    app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
    try:
        token, _ = await app.installation_token(
            owner, [name], {"actions": "write"}, access="workflow access", transport=transport
        )
    except GitHubAppError as e:
        raise BuilderDispatchError(str(e)) from e
    workflow = posixpath.basename(repository.workflow)  # GitHub takes the file's name for the workflow's id
    request = {"ref": MAIN.removeprefix("refs/heads/"), "inputs": {"version": version.label}}
    try:
        async with _github(token) as client:
            await _preflight(client, repository)
            # counted at its longest from here (`private_minutes`): a run may start though GitHub's answer is lost, and
            # is then found by its name in the repository asked, among its runs since (`adopt_runs`)
            await database_service.get_environments_db().note_builder(
                version.database_id,
                asked=True,
                asked_at=datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
                label=version.label,  # the run's name, though its environment be renamed
                repository=repository.name,
                repository_id=repository.repository_id,
            )
            answer = await client.post(f"/repos/{owner}/{name}/actions/workflows/{workflow}/dispatches", json=request)
            answer.raise_for_status()
    except httpx.HTTPStatusError as e:  # its message names the request and the status, never a header
        if _refused(e.response.status_code):  # GitHub started nothing: its run will spend no minute
            await database_service.get_environments_db().note_builder(version.database_id, asked=None)
        raise BuilderDispatchError(f"GitHub did not start {repository.name}'s workflow: {e}") from e
    except httpx.HTTPError as e:
        raise BuilderDispatchError(f"GitHub did not start {repository.name}'s workflow: {e}") from e
    run_id, html_url = _run_of(answer)
    if not await database_service.get_environments_db().set_builder_run(
        version.database_id, run_record(repository, recipe, read_back, run_id, html_url)
    ):  # its report will not be taken (`awaiting`): the run recorded first, if any, is the version's
        raise NotItsRunError(f"{version.label} has a run already, or is no longer resolving: run {run_id} is not its")
    return run_id


def _refused(status: int) -> bool:
    """That GitHub, answering ``status``, refused the request outright (a client error that is not a time-out or a
    request to slow down, either of which the request may have got past): for a dispatch, that no run was started."""
    return 400 <= status < 500 and status not in (408, 429)


async def _preflight(client: httpx.AsyncClient, repository: BuilderRepository) -> None:
    """Before any run is started (so no minute is spent and no log is written): the repository GitHub names
    ``repository`` is still the one configured, by its id and its owner's (not another that took the name), and private
    if it is a role's (a run's logs and artifacts are as visible as its repository), public if it is not (the cluster
    pulls its package anonymously). Its main's commit is not asked (that would need the App to read contents): a run at
    a commit not approved cannot report (`BuilderTokenVerifier`). Asked with the dispatch's own token (every App token
    may read a repository's metadata)."""
    answer = await client.get(f"/repos/{repository.name}")
    answer.raise_for_status()
    try:
        body = answer.json()
        found = (str(body["id"]), str(body["owner"]["id"]), body["private"])
    except (ValueError, TypeError, KeyError) as e:
        raise BuilderDispatchError(f"GitHub did not describe {repository.name}") from e
    if found[:2] != (repository.repository_id, repository.owner_id):
        raise BuilderDispatchError(f"{repository.name} is not the builder repository configured (its ids differ)")
    if found[2] is not (repository.role is not None):
        said = "public" if repository.role is not None else "private"
        raise BuilderDispatchError(f"{repository.name} is {said}: no run is started in it")


def _run_of(answer: httpx.Response) -> tuple[str, str]:
    """The run a dispatch's answer names, its id as GitHub Actions' tokens give it (a string), and its page."""
    if answer.status_code != 200:  # a 204: a run may have started, but which one is unknown, so none is believed
        raise BuilderDispatchError(f"GitHub started the workflow without naming its run (HTTP {answer.status_code})")
    try:
        body = answer.json()
        run_id, html_url = body["workflow_run_id"], body["html_url"]
    except (ValueError, TypeError, KeyError):
        run_id = html_url = None
    if type(run_id) is not int or run_id <= 0 or not isinstance(html_url, str):  # GitHub's int64; bool is no id
        raise BuilderDispatchError("GitHub's answer to the dispatch did not name the run it started")
    return str(run_id), html_url


def repository_for(version: EnvironmentVersion) -> BuilderRepository | None:
    """The builder repository a new builder version is built in: its role's private one when its record names a role
    (`service.create_composed`), else the public one; None when that repository is not configured (any longer)."""
    role = (version.spec or {}).get("builder", {}).get("role")
    return next((r for r in BuilderRepository.all_of(get_settings()) if r.role == role), None)


async def start(database_service: DatabaseService, version: EnvironmentVersion) -> None:
    """Dispatch a new builder version's run, as a task of its own, to its builder repository (`repository_for`); the
    version fails, saying why, if it cannot be."""
    try:
        run_id = await dispatch(database_service, version, repository_for(version))
    except NotItsRunError as e:  # the version's own run, if it has one, goes on
        logger.warning("The build of %s was not started again: %s", version.label, e)
        return
    except BuilderDispatchError as e:
        logger.warning("The build of %s was not started: %s", version.label, e)
        await database_service.get_environments_db().set_failure(
            version.database_id, f"its build could not be started: {e}"
        )
        return
    except Exception:
        logger.exception(f"The build of {version.label} could not be started")
        await database_service.get_environments_db().set_failure(version.database_id, "its build could not be started")
        return
    logger.info("The build of %s is the builder workflow's run %s", version.label, run_id)


# --- a run that does not report (step 2) ---------------------------------------------------------------------------

#: a finished run's conclusions, as GitHub's CLI lists them (`gh run list --status`, gh 2.95.0): its REST API's, and
#: `startup_failure`, a run whose workflow could not start; a failure says any other word as "ended"
_CONCLUSIONS = frozenset({
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "startup_failure",
    "success",
    "timed_out",
})


def failed_run(version: EnvironmentVersion) -> str:
    """Why a version fails whose run's trusted failure job reported: the run failed, by the page GitHub named for it
    when it was started (`run_record`); nothing the run sent."""
    return f"its build failed on GitHub: {(version.spec or {})['builder']['html_url']}"


def _ended(run: dict[str, Any], answer: object) -> str | None:
    """Why a version fails whose run (its record ``run``) GitHub describes as ``answer`` (`GET .../actions/runs/{id}`):
    re-run, since only a run's first attempt is taken, or ended (`completed`) without a report. None while it runs,
    or for an answer not in that form."""
    if not isinstance(answer, dict):
        return None
    attempt, status = answer.get("run_attempt"), answer.get("status")
    if type(attempt) is int and attempt != int(FIRST_ATTEMPT):
        return f"its build was re-run on GitHub, and only a run's first attempt is taken: {run['html_url']}"
    if status == "completed":
        conclusion = answer.get("conclusion")
        said = conclusion if isinstance(conclusion, str) and conclusion in _CONCLUSIONS else "ended"
        return f"its build's run on GitHub ended ({said}) without a report: {run['html_url']}"
    return None


async def watch_runs(database_service: DatabaseService) -> None:
    """One pass over the builder versions that await their run's report, so none waits forever, holding a build's
    place: each made `builder_run_deadline_seconds` ago fails, then each whose run GitHub says ended or was re-run.
    Each fails in one step that takes no version whose report was taken meanwhile (`fail_builder_run`). Each run is
    asked of the builder repository it was dispatched to (`dispatched_to`), with a token for that repository alone. A
    run GitHub does not say how stands, or whose repository is no longer configured, is left to the next pass, until
    the deadline, which holds with no builder repository configured too."""
    settings = get_settings()
    environments_db = database_service.get_environments_db()
    deadline = settings.builder_run_deadline_seconds
    late = await environments_db.fail_unreported_builder_versions(
        deadline, f"its build did not report within {deadline / 3600:g} hours"
    )
    if late:
        logger.warning("Builder versions %s did not report in time and failed", late)
    repositories = BuilderRepository.all_of(settings)
    awaiting = await environments_db.builder_versions_awaiting() if repositories else []
    runs: dict[BuilderRepository, list[EnvironmentVersion]] = {}
    for version in awaiting:
        repository = dispatched_to(version, repositories)
        if repository is None:
            logger.warning("%s's run is in a builder repository no longer configured", version.label)
            continue
        runs.setdefault(repository, []).append(version)
    for repository, versions in runs.items():
        await _watch(database_service, repository, versions)
    await adopt_runs(database_service)
    await measure_runs(database_service)


#: the most this server's clock and GitHub's may differ: a run is looked for from this long before its dispatch, and
#: until this long after its version's deadline (the run is known by its name; the times only bound the listing)
_CLOCK_MARGIN = datetime.timedelta(minutes=10)
#: the most pages of a workflow's runs listed: GitHub lists at most 1,000 runs for a query with `created`
_RUN_PAGES = 10


async def adopt_runs(database_service: DatabaseService) -> None:
    """Find the run of each failed private builder version whose dispatch was sent but whose answer was lost (it may
    have started a run, which would spend minutes unmeasured and uncancelled): by its name (the workflow's `run-name`,
    ``build <version>``, as dispatched), among the workflow's dispatched runs made from its dispatch to its version's
    deadline, in the repository it was asked of. One run so named, no other version's, is recorded as its
    (`note_builder`), then cancelled if still going and measured as any (`measure_runs`). Once that time has passed
    (GitHub may be slow to make a run, but not past a version's deadline), none so named means none started, so it no
    longer counts; more than one, or a record it cannot be looked for by, is no longer looked for, and stays counted at
    its longest."""
    settings = get_settings()
    repositories = tuple(r for r in BuilderRepository.all_of(settings) if r.role is not None)
    runs: dict[BuilderRepository, list[EnvironmentVersion]] = {}
    for version in await database_service.get_environments_db().builder_runs_lost():
        repository = dispatched_to(version, repositories)
        if repository is not None:
            runs.setdefault(repository, []).append(version)
    for repository, versions in runs.items():
        owner, name = repository.name.split("/")
        app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
        try:
            token, _ = await app.installation_token(
                owner, [name], {"actions": "read"}, access="workflow access", transport=transport
            )
        except GitHubAppError as e:
            logger.warning("%s's runs could not be listed: %s", repository.name, e)
            continue
        async with _github(token) as client:
            for version in versions:
                try:
                    await _adopt(database_service, client, repository, version)
                except (httpx.HTTPError, TypeError, ValueError) as e:
                    logger.warning("The run of %s could not be looked for: %s", version.label, e)


async def _adopt(
    database_service: DatabaseService,
    client: httpx.AsyncClient,
    repository: BuilderRepository,
    version: EnvironmentVersion,
) -> None:
    """`adopt_runs`' looking for one version's run. `TypeError` or `ValueError` for an answer not in its form."""
    environments_db = database_service.get_environments_db()
    record = (version.spec or {})["builder"]
    try:
        asked_at = datetime.datetime.fromisoformat(record["asked_at"])
        named_for = f"build {record.get('label', version.label)}"
        last = asked_at + datetime.timedelta(seconds=get_settings().builder_run_deadline_seconds) + _CLOCK_MARGIN
    except (KeyError, TypeError, ValueError):  # a record from before its dispatch kept when: looked for never again
        await environments_db.note_builder(version.database_id, lost="it cannot be looked for")
        logger.warning("The run of %s cannot be looked for: it stays counted at its longest", version.label)
        return
    late = datetime.datetime.now(datetime.UTC) > last  # this is the last look
    listed = await _runs_of(client, repository, f"{_iso(asked_at - _CLOCK_MARGIN)}..{_iso(last)}")
    named = []
    for run in listed:
        if isinstance(run, dict) and run.get("display_title") == named_for:
            run_id, html_url = run.get("id"), run.get("html_url")
            if type(run_id) is not int or run_id <= 0 or not isinstance(html_url, str):
                raise TypeError("GitHub's answer does not name the run")
            if await environments_db.builder_version_of_run(str(run_id)) is None:  # never another version's
                named.append((str(run_id), html_url))
    if len(named) == 1:
        await environments_db.note_builder(version.database_id, run_id=named[0][0], html_url=named[0][1])
        logger.info("%s's run, whose dispatch answer was lost, is run %s", version.label, named[0][0])
    elif named:
        logger.warning("%d runs are named for %s: none is taken as its", len(named), version.label)
        if late:
            await environments_db.note_builder(version.database_id, lost=f"{len(named)} runs are named for it")
    elif late:
        await environments_db.note_builder(version.database_id, asked=None)
        logger.info("%s's dispatch started no run: it no longer counts against the month's minutes", version.label)


def _iso(when: datetime.datetime) -> str:
    return when.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _runs_of(client: httpx.AsyncClient, repository: BuilderRepository, created: str) -> list[object]:
    """The builder workflow's dispatched runs made within ``created`` (a range, `from..to`), page by page.
    `ValueError` for answers that list only some of them, `TypeError` for one not in that form."""
    workflow = posixpath.basename(repository.workflow)
    listed: list[object] = []
    total: object = None
    for page in range(1, _RUN_PAGES + 1):
        answer = await client.get(
            f"/repos/{repository.name}/actions/workflows/{workflow}/runs",
            params={"event": DISPATCH, "created": created, "per_page": 100, "page": page},
        )
        answer.raise_for_status()
        body = answer.json()
        if not isinstance(body, dict) or not isinstance(body.get("workflow_runs"), list):
            raise TypeError("GitHub's answer does not list the workflow's runs")
        listed += body["workflow_runs"]
        total = body.get("total_count")
        if not body["workflow_runs"] or not isinstance(total, int) or len(listed) >= total:
            break
    if len(listed) != total:
        raise ValueError("GitHub's answers list only some of the workflow's runs")
    return listed


async def measure_runs(database_service: DatabaseService) -> None:
    """Keep the minutes each private builder version's ended run spent (`note_builder`), so the month's count
    (`private_minutes`) takes them in place of the run's longest: each job's time from start to end, of every attempt,
    rounded up to the minute, as GitHub bills it. A run not ended as a whole, at a commit not approved, that GitHub
    does not describe, or whose repository is no longer configured, is left (and counted at its longest) until a later
    pass. A run still going whose version failed (its deadline passed, it was re-run, or it failed after its report) is
    cancelled (`_cancel`): it spends no more than its failure job (which runs on a cancel, `always()`), and is measured
    once it ended. GitHub may describe it as still going while that job runs: it is then asked again, harmlessly."""
    settings = get_settings()
    repositories = {r.role: r for r in BuilderRepository.all_of(settings) if r.role is not None}
    unmeasured = await database_service.get_environments_db().builder_runs_unmeasured()
    runs: dict[BuilderRepository, list[EnvironmentVersion]] = {}
    for version in unmeasured:
        repository = dispatched_to(version, tuple(repositories.values()))
        if repository is not None:
            runs.setdefault(repository, []).append(version)
    for repository, versions in runs.items():
        await _measure(database_service, repository, versions)


async def _measure(
    database_service: DatabaseService, repository: BuilderRepository, versions: list[EnvironmentVersion]
) -> None:
    """`measure_runs`' measuring of one role's builder repository's runs, ``versions``'."""
    settings = get_settings()
    owner, name = repository.name.split("/")
    app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
    try:
        token, _ = await app.installation_token(
            owner, [name], {"actions": "read"}, access="workflow access", transport=transport
        )
    except GitHubAppError as e:
        logger.warning("%s's runs could not be measured: %s", repository.name, e)
        return
    going: list[tuple[str, EnvironmentVersion]] = []
    async with _github(token) as client:
        for version in versions:
            run_id = (version.spec or {})["builder"]["run_id"]
            run = f"/repos/{owner}/{name}/actions/runs/{run_id}"
            try:
                described = await _described(client, run)
                if described.get("status") != "completed":
                    if version.state == VersionState.FAILED:
                        going.append((run_id, version))
                    continue
                if described.get("head_sha") not in repository.approved_workflow_shas:
                    logger.warning("Run %s is at a commit not approved: it stays counted at its longest", run)
                    continue
                minutes = _billed_minutes(await _jobs_of(client, run))
            except (httpx.HTTPError, TypeError, ValueError) as e:
                logger.warning("Run %s of %s could not be measured: %s", run_id, version.label, e)
                continue
            if minutes is not None:
                await database_service.get_environments_db().note_builder(version.database_id, minutes=minutes)
    if going:
        await _cancel(app, repository, going)


async def _described(client: httpx.AsyncClient, run: str) -> dict[str, Any]:
    """How GitHub describes ``run`` (`GET /repos/{owner}/{repo}/actions/runs/{id}`): whether it ended as a whole (a job
    not yet scheduled is not listed among its jobs), and at which commit. `TypeError` for an answer not in that form."""
    answer = await client.get(run)
    answer.raise_for_status()
    body = answer.json()
    if not isinstance(body, dict):
        raise TypeError("GitHub's answer does not describe the run")
    return body


async def _cancel(app: GitHubApp, repository: BuilderRepository, going: list[tuple[str, EnvironmentVersion]]) -> None:
    """Cancel each of ``going``'s runs, still going though its version failed, with a token for ``repository`` alone,
    with `actions: write` alone (minted only when a run is to be cancelled). A run that ended meanwhile (409) is left;
    one GitHub does not cancel is tried again at the next pass."""
    owner, name = repository.name.split("/")
    try:
        token, _ = await app.installation_token(
            owner, [name], {"actions": "write"}, access="workflow access", transport=transport
        )
    except GitHubAppError as e:
        logger.warning("%s's runs could not be cancelled: %s", repository.name, e)
        return
    async with _github(token) as client:
        for run_id, version in going:
            try:
                answer = await client.post(f"/repos/{owner}/{name}/actions/runs/{run_id}/cancel")
                if answer.status_code == httpx.codes.CONFLICT:
                    continue  # it ended meanwhile
                answer.raise_for_status()
            except httpx.HTTPError as e:
                logger.warning(
                    "Run %s of %s, whose version failed, could not be cancelled: %s", run_id, version.label, e
                )
                continue
            logger.info("Run %s of %s, whose version failed, was asked to cancel", run_id, version.label)


#: the most pages of a run's jobs asked for: far more than the workflow's four jobs over any attempts it is re-run
_JOB_PAGES = 10


async def _jobs_of(client: httpx.AsyncClient, run: str) -> list[object]:
    """Every job of every attempt of ``run`` (`GET {run}/jobs?filter=all`, whose default is the latest attempt's alone),
    page by page. `ValueError` for answers that list only some of them, `TypeError` for one not in that form."""
    jobs: list[object] = []
    for page in range(1, _JOB_PAGES + 1):
        answer = await client.get(f"{run}/jobs", params={"filter": "all", "per_page": 100, "page": page})
        answer.raise_for_status()
        body = answer.json()
        if not isinstance(body, dict) or not isinstance(body.get("jobs"), list):
            raise TypeError("GitHub's answer does not list the run's jobs")
        jobs += body["jobs"]
        if not body["jobs"] or len(jobs) >= body.get("total_count", 0):
            break
    if len(jobs) != body.get("total_count"):
        raise ValueError("GitHub's answers list only some of the run's jobs")
    return jobs


def _billed_minutes(jobs: list[object]) -> int | None:
    """The minutes a run's ``jobs`` (`_jobs_of`) spent, each job's rounded up to the minute; None while any has not
    ended. A job skipped spent none. `TypeError` for a job not in that form."""
    minutes = 0
    for job in jobs:
        if not isinstance(job, dict) or job.get("status") != "completed":
            return None
        if job.get("conclusion") == "skipped":
            continue
        started, ended = job.get("started_at"), job.get("completed_at")
        if not isinstance(started, str) or not isinstance(ended, str):
            raise TypeError("a finished job's times are missing")
        seconds = (datetime.datetime.fromisoformat(ended) - datetime.datetime.fromisoformat(started)).total_seconds()
        minutes += max(0, math.ceil(seconds / 60))
    return minutes


async def _watch(
    database_service: DatabaseService, repository: BuilderRepository, versions: list[EnvironmentVersion]
) -> None:
    """`watch_runs`' asking of one builder repository about its runs, ``versions``'."""
    settings = get_settings()
    environments_db = database_service.get_environments_db()
    owner, name = repository.name.split("/")
    app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
    try:
        token, _ = await app.installation_token(
            owner, [name], {"actions": "read"}, access="workflow access", transport=transport
        )
    except GitHubAppError as e:
        logger.warning("%s's runs could not be asked after: %s", repository.name, e)
        return
    async with _github(token) as client:
        for version in versions:
            run = (version.spec or {})["builder"]
            try:
                answer = await client.get(f"/repos/{owner}/{name}/actions/runs/{run['run_id']}")
                answer.raise_for_status()
                described = answer.json()
            except (httpx.HTTPError, ValueError) as e:  # its message names the request and the status, never a header
                logger.warning("GitHub did not say how run %s of %s stands: %s", run["run_id"], version.label, e)
                continue
            why = _ended(run, described)
            if why is not None and await environments_db.fail_builder_run(version.database_id, run["run_id"], why):
                logger.warning("%s failed: %s", version.label, why)


# --- the run's report (B4, B5) ---------------------------------------------------------------------------------------

#: the most a run's report may hold: its lock and its read-back. A composed version's lock and interfaces are some
#: hundreds of kilobytes together (registry_env's lock is 50 KB gzipped); a report well past that is refused.
MAX_REPORT_BYTES = 4 * 1024 * 1024
#: a code point Postgres cannot store, in text or in JSON: NUL, or half of a surrogate pair (a whole pair is decoded)
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
_CANNOT_STORE = "holds text the service cannot store (a NUL character, or half of a surrogate pair)"


#: the deepest a stored read-back file may nest, in objects and arrays: far below what Postgres refuses (past its stack
#: depth: Postgres 15 refuses 20,000 levels and stores 10,000), and registry_env's interfaces are 4 deep
MAX_JSON_DEPTH = 64


def _storable(text: str) -> bool:
    return _UNSTORABLE.search(text) is None


class BuilderReport(BaseModel):
    """What a run's trusted publish job reports: its image, and, as the run's untrusted build job made them, the
    version's lock and what the build read back from the image (the files an inspection leaves beside a built image,
    `contents.py`). The image is the public builder repository's digest of the image it pushed to its package, or a
    role's private repository's run artifact "image" (a zip of the image.tar `docker save` wrote): its id, and the size
    and sha256 the publish job measured of the image.tar in it, which the artifact downloaded is checked against."""

    model_config = ConfigDict(extra="forbid")

    digest: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$", description="The pushed image's manifest digest"
    )
    image_artifact_id: int | None = Field(default=None, gt=0, strict=True, description='The run\'s artifact "image"')
    image_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", description="The image.tar's sha256")
    image_bytes: int | None = Field(default=None, gt=0, strict=True, description="The image.tar's size, in bytes")
    lock: str = Field(min_length=1, description=f"The {pixi.LOCK_FILE} the build locked the version's workspace to")
    read_back: dict[str, str] = Field(default_factory=dict, description="What the build read back, by file")

    @field_validator("lock")
    @classmethod
    def _storable_lock(cls, lock: str) -> str:
        if not _storable(lock):
            raise ValueError(f"it {_CANNOT_STORE}")
        return lock

    @field_validator("read_back")
    @classmethod
    def _inspections_only(cls, read_back: dict[str, str]) -> dict[str, str]:
        """Only the files an inspection writes (`build_k8s.INSPECTIONS`), not named back: a run's names are its own;
        each storable as it was sent (a JSON file's escapes are decoded and checked in `_checked`)."""
        if not set(read_back) <= set(INSPECTIONS):
            raise ValueError(f"it may hold only {', '.join(INSPECTIONS)}")
        if not all(_storable(text) for text in read_back.values()):
            raise ValueError(f"it {_CANNOT_STORE}")
        return read_back

    @model_validator(mode="after")
    def _one_image(self) -> Self:
        artifact = (self.image_artifact_id, self.image_sha256, self.image_bytes)
        if self.digest is None and None in artifact:
            raise ValueError("it names its image by a digest, or by its artifact's id, sha256 and size")
        if self.digest is not None and artifact != (None, None, None):
            raise ValueError("it names its image by a digest or by an artifact, not both")
        return self


class ReportError(ValueError):
    """A run's report that cannot be taken: why, as its version's failure says it."""


def package_of(repository: BuilderRepository) -> str:
    """The builder repository's own package, where its runs push their images: GitHub's registry names it only in
    lowercase."""
    return f"ghcr.io/{repository.name.lower()}"


def image_of(repository: BuilderRepository, digest: str) -> str:
    """The image a run reported: in the builder repository's own package, by digest. Only the digest is the run's: a
    run cannot name an image anywhere else."""
    return f"{package_of(repository)}@{digest}"


def in_package(image: str) -> bool:
    """Whether ``image`` (``<registry>[:<port>]/<path>[:<tag>]@<digest>``) names a configured builder repository's
    package (the public one's or a role's), the way a pull would reach it: its registry cased any way and with or
    without its port, a tag or none before the digest. Images there are built from code no one reviewed: only a
    builder version may use one, and only pulls it (B4a); made an image version, one would be read back here, running
    that code in this cluster. False with no builder repository configured, and for a name with no registry (Docker
    Hub's)."""
    registry, _, path = image.split("@", 1)[0].lower().partition("/")
    folder, _, name = path.rpartition("/")
    named = "/".join(part for part in (registry.partition(":")[0], folder, name.partition(":")[0]) if part)
    repositories = BuilderRepository.all_of(get_settings())
    return any(named == package_of(repository) for repository in repositories)


class _UnstorableNumberError(ValueError):
    pass


def _finite(literal: str) -> float:
    """A JSON number as a float, refusing one past a float's range (1e400): JSON in Postgres holds no infinity."""
    number = float(literal)
    if not math.isfinite(number):
        raise _UnstorableNumberError(literal)
    return number


def _not_finite(literal: str) -> float:
    raise _UnstorableNumberError(literal)  # NaN, Infinity, -Infinity: Python's json reads them; JSON has none


def _walk(value: object) -> Iterator[tuple[object, int]]:
    """Each item of a decoded JSON value, keys included, with how deep it is (the value itself is 1 deep)."""
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        yield item, depth
        if isinstance(item, dict):
            pending.extend((key, depth + 1) for key in item)
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)


def _parsed(text: str, file: str, *, stored: bool) -> object:
    """``text`` as JSON, or `ReportError` saying why not. Nesting past Python's recursion limit is said as nesting
    whatever the Python: 3.13's parser stops at about 1,000 levels, 3.14's goes on (and `_checked` then counts)."""
    try:
        return json.loads(text, parse_constant=_not_finite, parse_float=_finite) if stored else json.loads(text)
    except _UnstorableNumberError:
        raise ReportError(
            f"its {file} holds a number the service cannot store (NaN, or past a float's range)"
        ) from None
    except RecursionError:
        deep = f"is nested deeper than {MAX_JSON_DEPTH} levels" if stored else "is nested too deep to read"
        raise ReportError(f"its {file} {deep}") from None
    except ValueError:
        raise ReportError(f"its {file} is not JSON") from None


def _checked(text: str | None, file: str, model: type[BaseModel] | None, *, stored: bool) -> None:
    """`ReportError` unless ``text``, when given, is a JSON object (an instance of ``model``, when given) whose strings
    Postgres can store (they reach the version's findings), as decoded: no NUL, no half of a surrogate pair. A file
    the version keeps (``stored``) must be storable whole: no NaN or infinite number, none past ``MAX_JSON_DEPTH``."""
    if text is None:
        return
    value = _parsed(text, file, stored=stored)
    if not isinstance(value, dict):
        raise ReportError(f"its {file} is not a JSON object")
    for item, depth in _walk(value):
        if stored and depth > MAX_JSON_DEPTH and isinstance(item, (dict, list)):  # what it holds is no deeper
            raise ReportError(f"its {file} is nested deeper than {MAX_JSON_DEPTH} levels")
        if isinstance(item, str) and not _storable(item):
            raise ReportError(f"its {file} {_CANNOT_STORE}")
    if model is not None:
        try:
            model.model_validate(value)
        except ValidationError:
            raise ReportError(f"its {file} is not in the form an inspection writes") from None


def judged(version: EnvironmentVersion, report: BuilderReport) -> "Readings":
    """The report's read-back, each file checked against its form and found storable, then judged by the generic
    compliance checks (`contents.readings`); `ReportError` for one that cannot be."""
    from compose_api.environments.contents import readings
    from compose_api.registry.environments import InterfaceManifest

    files = report.read_back
    _checked(files.get("interfaces.json"), "interfaces.json", InterfaceManifest, stored=True)
    _checked(files.get("types.json"), "types.json", None, stored=False)  # judged with, never kept
    return readings(version, files)


async def take_report(
    database_service: DatabaseService, version: EnvironmentVersion, word: RunWord, report: BuilderReport
) -> tuple[ReportOutcome, EnvironmentVersion | None, SimulatorVersion]:
    """Take the report of the run ``word`` (verified) for ``version``: its read-back judged (`ReportError` before
    anything is recorded), its image's simulator (a prebuilt definition, `simulation/prebuilt.py`), then the version
    given it all and made `building` in one step that only a version still awaiting that run takes
    (`take_builder_report`). The outcome, the version as it stands, and the simulator.

    Both under the image's container lock, the one a fetch of it holds (`handlers`): reports of one new image make
    one simulator, and no fetch of it starts until a version holds it as a builder's, so pull-only."""
    if word.repository.role is not None:
        if report.digest is not None:
            raise ReportError("a role's private repository's image cannot be pulled: its run reports its artifact")
        return await _take_artifact_report(database_service, version, word, report)
    if report.digest is None:
        raise ReportError("the public builder repository's run pushes its image: it reports the image's digest")
    read = await asyncio.to_thread(judged, version, report)  # bounded, but CPU: off the event loop
    image = image_of(word.repository, report.digest)
    return await _record(database_service, version, word, report, read, prebuilt_definition(image), image, None)


async def _take_artifact_report(
    database_service: DatabaseService, version: EnvironmentVersion, word: RunWord, report: BuilderReport
) -> tuple[ReportOutcome, EnvironmentVersion | None, SimulatorVersion]:
    """A private build's report: its image is the artifact the run uploaded, not a pull. Refused before anything is
    recorded when the image exceeds the cap (``builder_artifact_max_bytes``): the conversion Job never starts for it.

    The image's name is the builder package and the artifact's sha256 (``image_of``-style, so `in_package` recognises
    it). It is a docker-archive's digest, not a registry manifest digest: no pull ever uses it (a role package cannot
    be pulled), and the simulator is keyed by the same hash."""
    sha256, size, artifact_id = report.image_sha256, report.image_bytes, report.image_artifact_id
    if sha256 is None or size is None or artifact_id is None:
        raise ReportError("a private build's report must give its image's artifact, sha256 and size")
    cap = get_settings().builder_artifact_max_bytes
    if size > cap:
        raise ReportError(f"the image is {size} bytes: over the {cap}-byte cap, so it is not taken")
    read = await asyncio.to_thread(judged, version, report)  # bounded, but CPU: off the event loop
    image = f"{package_of(word.repository)}@sha256:{sha256}"
    artifact = {
        "run_id": word.run_id,
        "repository": word.repository.name,
        "repository_id": word.repository.repository_id,
        "image_artifact_id": artifact_id,
        "image_sha256": sha256,
        "image_bytes": size,
    }
    return await _record(database_service, version, word, report, read, artifact_definition(sha256), image, artifact)


async def _record(
    database_service: DatabaseService,
    version: EnvironmentVersion,
    word: RunWord,
    report: BuilderReport,
    read: "Readings",
    definition: ContainerizationFileRepr,
    image: str,
    artifact: dict[str, Any] | None,
) -> tuple[ReportOutcome, EnvironmentVersion | None, SimulatorVersion]:
    lock = pixi.PixiLock(report.lock)
    simulator_db = database_service.get_simulator_db()
    async with simulator_db.container_lock(get_singularity_hash(definition)):
        simulator = await builds.simulator_for(simulator_db, definition)
        build = BuilderBuild(
            simulator_id=simulator.database_id,
            image=image,
            lock=lock.text,
            lock_sha256=lock.sha256,
            installed=read.installed,
            interfaces=read.interfaces,
            findings=read.findings,
            artifact=artifact,
        )
        outcome, stood = await database_service.get_environments_db().take_builder_report(
            version.database_id, word.run_id, build
        )
    return outcome, stood, simulator
