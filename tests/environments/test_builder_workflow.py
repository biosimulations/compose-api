"""The builder workflow the builder repository runs (assets/builder/.github/workflows/build.yml; docs/plan-builder-
versions.md, B3, B5), read as GitHub reads it: what each of its jobs may do, and what it asks of the service.

compose-api believes a run only through the OIDC tokens of the jobs that run none of the builder's code, and cannot
tell one job of a run from another by its token (GitHub gives a token no job claim): so the build job must be unable to
ask for one. That, and each property below, is the file's own, and an administrator approves the file by its commit
(BUILDER_WORKFLOW_SHAS). That GitHub runs it so is proven only live, in a builder repository (open question 1)."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from compose_api.config import Settings
from compose_api.environments import builder, pixi
from compose_api.environments.builder import BuilderReport
from compose_api.environments.builder_tokens import BuilderRepository, Endpoint
from compose_api.simulation.build_k8s import INSPECTIONS

BUILDER = Path(__file__).parents[2] / "assets" / "builder"
WORKFLOW_FILE = BUILDER / Settings.model_fields["builder_workflow"].default
#: the jobs that run none of the builder's code, and the endpoint each one's token is for
TRUSTED: dict[str, Endpoint] = {"fetch": "fetch", "publish": "report", "failure": "failure"}
ENDPOINTS: tuple[Endpoint, ...] = ("fetch", "report", "failure")


@pytest.fixture(scope="module")
def workflow() -> dict[Any, Any]:
    read: dict[Any, Any] = yaml.safe_load(WORKFLOW_FILE.read_text())
    return read


def _script(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def _loop(script: str, over: str) -> set[str]:
    """The names a script's `for name in ...; do` loop goes over, the first one whose list holds ``over``."""
    found = [m.group(1).split() for m in re.finditer(r"for name in ([^;]+); do", script)]
    [names] = [names for names in found if over in names]
    return set(names)


def test_it_is_the_file_the_builder_repository_runs_by_default() -> None:
    assert WORKFLOW_FILE.relative_to(BUILDER).as_posix() == ".github/workflows/build.yml"
    assert WORKFLOW_FILE.is_file()


def test_only_a_dispatch_naming_the_version_starts_it(workflow: dict[Any, Any]) -> None:
    triggers = workflow[True]  # YAML 1.1 reads the key `on` as true
    assert list(triggers) == ["workflow_dispatch"]
    assert list(triggers["workflow_dispatch"]["inputs"]) == ["version"]  # as `builder.dispatch` gives it


def test_only_the_jobs_that_run_none_of_the_builders_code_may_ask_for_a_token(workflow: dict[Any, Any]) -> None:
    assert workflow["permissions"] == {}
    jobs = workflow["jobs"]
    assert set(jobs) == {*TRUSTED, "build"}
    assert jobs["build"]["permissions"] == {}
    assert jobs["fetch"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["permissions"] == {"id-token": "write", "packages": "write", "actions": "read"}
    assert jobs["failure"]["permissions"] == {"id-token": "write"}
    assert "ACTIONS_ID_TOKEN_REQUEST" not in _script(jobs["build"])
    assert "env" not in jobs["build"] and not any("env" in step for step in jobs["build"]["steps"])


def test_each_trusted_job_asks_for_a_token_for_its_own_endpoint_alone(workflow: dict[Any, Any]) -> None:
    """Its audience is the endpoint's as the service checks it (`BuilderRepository.audience_of`): compose-api's URL,
    the builder repository's COMPOSE_API_URL, which is its BUILDER_AUDIENCE, then /builder/<endpoint>."""
    repository = BuilderRepository("o/r", "1", "2", ".github/workflows/build.yml", frozenset(), "$SERVICE")
    for job, endpoint in TRUSTED.items():
        [step] = [s for s in workflow["jobs"][job]["steps"] if "$ACTIONS_ID_TOKEN_REQUEST_URL" in s.get("run", "")]
        assert step["env"]["SERVICE"] == "${{ vars.COMPOSE_API_URL }}"
        # its audience is the service's URL with no trailing slash, as the verifier takes it, however it is set
        assert step["run"].index("SERVICE=${SERVICE%/}") < step["run"].index("--arg url")
        assert f'--arg url "{repository.audience_of(endpoint)}"' in step["run"]
        assert step["run"].count("$ACTIONS_ID_TOKEN_REQUEST_URL&audience=$audience") == 1
        assert {e for e in ENDPOINTS if f"/builder/{e}" in _script(workflow["jobs"][job])} == {endpoint}


def test_nothing_a_job_makes_reaches_a_script_but_as_data(workflow: dict[Any, Any]) -> None:
    """No expression is put into a script (a job's own values come through `env`), no job hands on outputs, and the
    file names no secret."""
    for name, job in workflow["jobs"].items():
        assert "outputs" not in job, name
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), (name, step.get("name"))
    assert re.search(r"\$\{\{[^}]*\bsecrets\b", WORKFLOW_FILE.read_text()) is None


def test_no_job_uses_the_actions_cache(workflow: dict[Any, Any]) -> None:
    assert workflow["cache-mode"] == "none"
    for name, job in workflow["jobs"].items():
        assert "cache-mode" not in job, name


def test_every_action_is_pinned_by_its_commit(workflow: dict[Any, Any]) -> None:
    actions = [step["uses"] for job in workflow["jobs"].values() for step in job["steps"] if "uses" in step]
    assert actions
    for action in actions:
        assert re.fullmatch(r"actions/(upload|download)-artifact@[0-9a-f]{40}", action), action


def test_the_failure_job_reports_any_run_that_did_not_publish(workflow: dict[Any, Any]) -> None:
    """A job that failed, timed out or was cancelled, or the run cancelled: GitHub's docs define a job's result after
    each, and not whether `failure()` holds after a time-out."""
    failure = workflow["jobs"]["failure"]
    assert failure["needs"] == ["fetch", "build", "publish"]
    assert failure["if"] == "always() && github.run_attempt == '1' && needs.publish.result != 'success'"


def test_the_run_builds_from_the_files_it_is_given_and_reports_what_the_service_takes(
    workflow: dict[Any, Any],
) -> None:
    jobs = workflow["jobs"]
    fetch, build, publish = (_script(jobs[name]) for name in ("fetch", "build", "publish"))
    # the files `builder.bundle_of` gives a run, as named there, and the recipe's build context once it is locked
    given = {pixi.TOML_FILE, pixi.RUNNER_FILE, pixi.OCI_RECIPE, builder.READ_BACK}
    assert _loop(fetch, pixi.OCI_RECIPE) == given
    assert set(pixi.OCI_CONTEXT) <= given | {pixi.LOCK_FILE} and "pixi lock" in build
    # each reading `read_back_of`'s script leaves, under the name a report carries it
    assert _loop(build, "installed.txt") == set(INSPECTIONS)
    # the report's fields, all of them between its two forms: a public run's image, in the package the service names
    # (`builder.package_of`); a private run's, as its artifact "image", the one the build job uploads
    reports = re.findall(r"'\{((?:digest|image_artifact_id): [^']+)\}'", publish)
    fields = [{field.split(":")[0].strip() for field in report.split(",")} for report in reports]
    assert fields == [
        {"image_artifact_id", "image_sha256", "image_bytes", "lock", "read_back"},
        {"digest", "lock", "read_back"},
    ]
    assert set().union(*fields) == set(BuilderReport.model_fields)
    [upload] = [s for s in jobs["build"]["steps"] if s.get("with", {}).get("path") == "image.tar"]
    assert upload["with"]["name"] == "image" and "archive" not in upload["with"]  # zipped, as the service downloads it
    assert "/actions/runs/$RUN_ID/artifacts?name=image" in publish
    [find] = [s for s in jobs["publish"]["steps"] if s.get("name") == "Find the run's image"]
    [download] = [s for s in jobs["publish"]["steps"] if "artifact-ids" in s.get("with", {})]
    assert download["with"]["artifact-ids"] == f"${{{{ steps.{find['id']}.outputs.id }}}}"  # the one measured
    assert jobs["publish"]["steps"].index(find) < jobs["publish"]["steps"].index(download)
    assert jobs["publish"]["steps"][-1]["env"]["PRIVATE"] == "${{ github.event.repository.private }}"
    assert "package=\"ghcr.io/$(printf '%s' \"$REPOSITORY\" | tr '[:upper:]' '[:lower:]')\"" in publish
    assert jobs["publish"]["steps"][-1]["env"]["REPOSITORY"] == "${{ github.repository }}"
    assert jobs["publish"]["environment"] == "publish"


def test_a_run_is_counted_at_no_fewer_minutes_than_its_jobs_may_take(workflow: dict[Any, Any]) -> None:
    """Falsified if a job's time limit is raised, or a job added (or one made many by a matrix, or by calling another
    workflow), or a job moved to a runner billed at more than a minute a minute, without the minutes each private run
    is counted at until measured (`RUN_MINUTES`) following: a month's private builds could then pass their ceiling."""
    from compose_api.environments.builder_tokens import RUN_MINUTES

    jobs = workflow["jobs"].values()
    assert all("strategy" not in job and "uses" not in job for job in jobs)
    # a standard Linux runner's minute is billed as one (Windows', macOS' and larger runners' at more)
    assert {job["runs-on"] for job in jobs} == {"ubuntu-24.04"}
    limits = [job["timeout-minutes"] for job in jobs]
    assert all(type(limit) is int for limit in limits)  # an expression's would be known only at run time
    assert sum(limits) + 2 * len(limits) == RUN_MINUTES


def test_no_job_runs_in_a_re_run(workflow: dict[Any, Any]) -> None:
    """Falsified if a job may run when the run is re-run: its minutes would be spent again (anyone who may re-run it
    could spend the month's minutes), though compose-api takes no word from a re-run."""
    for name, job in workflow["jobs"].items():
        assert "github.run_attempt == '1'" in job["if"].split(" && "), name
