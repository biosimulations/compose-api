"""A builder version's run of the builder workflow (docs/plan-builder-versions.md, B3-B5): what the service keeps of the
run it dispatched, and what that run's trusted jobs are given.

A builder version stays `resolving` from its creation until its run's verified report: it is not runnable
(`versions.RUNNABLE`), it is counted among the builds under way, and it is never built in this cluster, since a build
needs the simulator only its report gives it.
"""

from typing import Any

from pydantic import BaseModel, Field

from compose_api.db.database_service import DatabaseService
from compose_api.environments import pixi
from compose_api.environments.builder_tokens import RunWord
from compose_api.simulation.models import EnvironmentVersion, VersionState

#: a dispatched run's first attempt: github.run_attempt "begins at 1 for the workflow run's first attempt, and
#: increments with each re-run" (docs.github.com, actions/reference/workflows-and-actions/contexts). A re-run, which
#: the service did not ask for, is given nothing.
FIRST_ATTEMPT = "1"


class BuilderBundle(BaseModel):
    """What a run's trusted jobs build from: the image's build context, all but the lock, which the build makes."""

    version: str = Field(description="The version the run builds, as `environment@number`")
    pixi_image: str = Field(description="The image the recipe starts from, whose pixi locks the workspace")
    files: dict[str, str] = Field(description=f"By name: {pixi.TOML_FILE}, {pixi.RUNNER_FILE}, {pixi.OCI_RECIPE}")


def run_record(version: EnvironmentVersion, run_id: str, html_url: str) -> dict[str, Any]:
    """What a dispatched version keeps of its run, as its spec's `builder`: the run, and the recipe it builds, rendered
    once from the version's own record, so the run's jobs are given the same files whatever this service becomes while
    the run lasts."""
    spec = version.spec or {}
    recipe = pixi.oci_recipe_of(
        spec["pixi_toml"],
        list(spec.get("types", [])),
        spec["pixi_image"],
        list(spec.get("run_environment", [])),
        dict(spec.get("image_environment", {})),
    )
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
