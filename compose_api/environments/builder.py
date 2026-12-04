"""A builder version's run of the builder workflow (docs/plan-builder-versions.md, B3-B5): what the service keeps of the
run it dispatched, and what that run's trusted jobs are given.

A builder version stays `resolving` from its creation until its run's verified report: it is not runnable
(`versions.RUNNABLE`), it is counted among the builds under way, and it is never built in this cluster, since a build
needs the simulator only its report gives it.
"""

import logging
import posixpath
from typing import Any

import httpx
from pydantic import BaseModel, Field

from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService
from compose_api.environments import pixi
from compose_api.environments.builder_tokens import MAIN, BuilderRepository, RunWord
from compose_api.environments.github_app import GITHUB_API, GitHubApp, GitHubAppError
from compose_api.simulation.models import EnvironmentVersion, VersionState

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


class BuilderDispatchError(Exception):
    """The builder workflow was not started, or GitHub did not name the run it started; never a token or a key."""


class BuilderBundle(BaseModel):
    """What a run's trusted jobs build from: the image's build context, all but the lock, which the build makes."""

    version: str = Field(description="The version the run builds, as `environment@number`")
    pixi_image: str = Field(description="The image the recipe starts from, whose pixi locks the workspace")
    files: dict[str, str] = Field(description=f"By name: {pixi.TOML_FILE}, {pixi.RUNNER_FILE}, {pixi.OCI_RECIPE}")


def recipe_of(version: EnvironmentVersion) -> str:
    """The recipe a version's run builds, rendered from the version's own record, before the run is started."""
    spec = version.spec or {}
    return pixi.oci_recipe_of(
        spec["pixi_toml"],
        list(spec.get("types", [])),
        spec["pixi_image"],
        list(spec.get("run_environment", [])),
        dict(spec.get("image_environment", {})),
    )


def run_record(recipe: str, run_id: str, html_url: str) -> dict[str, Any]:
    """What a dispatched version keeps of its run, as its spec's `builder`: the run, and the recipe it builds
    (`recipe_of`), rendered once, so the run's jobs are given the same files whatever this service becomes while the
    run lasts."""
    return {"run_id": run_id, "html_url": html_url, "recipe": recipe}


async def awaiting(database_service: DatabaseService, word: RunWord) -> EnvironmentVersion | None:
    """The version the run was dispatched for, while it awaits the run's report; None for a run this service did not
    dispatch, a re-run of one it did, or a run whose version has had its report or failed."""
    version = await database_service.get_environments_db().builder_version_of_run(word.run_id)
    if version is None or version.state != VersionState.RESOLVING or word.run_attempt != FIRST_ATTEMPT:
        return None
    return version


def bundle_of(version: EnvironmentVersion) -> BuilderBundle:
    """The files of a dispatched version's run, as its record keeps them."""
    recorded = version.spec or {}
    files = {
        pixi.TOML_FILE: recorded["pixi_toml"],
        pixi.RUNNER_FILE: recorded["runner"],
        pixi.OCI_RECIPE: recorded["builder"]["recipe"],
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


async def dispatch(database_service: DatabaseService, version: EnvironmentVersion) -> str:
    """Start the builder workflow at main for ``version`` and record the run it started (`run_record`); the run's id.
    The token is the builder App's, for the builder repository alone, with `actions: write` alone."""
    settings = get_settings()
    repository = BuilderRepository.of(settings)
    if repository is None:
        raise BuilderDispatchError("this service takes no builder versions")
    recipe = recipe_of(version)  # a record it cannot be made from fails the version before any run is started
    owner, name = repository.name.split("/")
    app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
    try:
        token, _ = await app.installation_token(
            owner, [name], {"actions": "write"}, access="workflow access", transport=transport
        )
    except GitHubAppError as e:
        raise BuilderDispatchError(str(e)) from e
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": DISPATCH_API_VERSION,
    }
    workflow = posixpath.basename(repository.workflow)  # GitHub takes the file's name for the workflow's id
    request = {"ref": MAIN.removeprefix("refs/heads/"), "inputs": {"version": version.label}}
    try:
        async with httpx.AsyncClient(base_url=GITHUB_API, headers=headers, timeout=30, transport=transport) as client:
            answer = await client.post(f"/repos/{owner}/{name}/actions/workflows/{workflow}/dispatches", json=request)
            answer.raise_for_status()
    except httpx.HTTPError as e:  # its message names the request and the status, never a header
        raise BuilderDispatchError(f"GitHub did not start {repository.name}'s workflow: {e}") from e
    run_id, html_url = _run_of(answer)
    await database_service.get_environments_db().set_builder_run(
        version.database_id, run_record(recipe, run_id, html_url)
    )
    return run_id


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


async def start(database_service: DatabaseService, version: EnvironmentVersion) -> None:
    """Dispatch a new builder version's run, as a task of its own; the version fails, saying why, if it cannot be."""
    try:
        run_id = await dispatch(database_service, version)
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
