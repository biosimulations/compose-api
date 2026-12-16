"""Stand-ins for what a builder version talks to (docs/plan-builder-versions.md, B5): GitHub's OIDC issuer, whose tokens
the builder workflow's trusted jobs bring, and GitHub's REST API as the builder App sees it, which starts the workflow.

The tokens are shaped as GitHub's example (docs.github.com, actions/concepts/security/openid-connect: ids and run
numbers are strings), and every claim the service checks is in GitHub's live `claims_supported`
(token.actions.githubusercontent.com/.well-known/openid-configuration, read 2026-12-04). The dispatch is answered as
its documentation gives it (rest/actions/workflows, "Create a workflow dispatch event", API version 2026-03-10: a 200
with `workflow_run_id`, `run_url`, `html_url`). That GitHub answers so for a real builder repository, and what a real
job's token carries, are proven live only once one exists (docs/plan-builder-versions.md, open question 1)."""

import json
import time
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from compose_api.api.main import app
from compose_api.authentication import JwksCache
from compose_api.config import get_settings, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import EnvironmentsORMExecutor
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import builder, lifecycle
from compose_api.environments.builder_tokens import (
    GITHUB_ACTIONS_ISSUER,
    GITHUB_ACTIONS_JWKS,
    BuilderRepository,
    BuilderVerifiers,
    get_builder_verifier,
)
from compose_api.simulation import build_k8s
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.private_source_fixtures import APP_ID, TOKEN, FakeGitHub

#: process-bigraph-lang's describe script as `build_k8s.describe_script` fetches it from GitHub, stood in for
DESCRIBE = "import json, sys\nprint(json.dumps({'described': sys.argv[1:]}))\n"
APPROVED = "1" * 40
OTHER_COMMIT = "2" * 40
RUN = "13801234567"  # the run FakeGitHubActions' tokens come from, and the one FakeBuilderGitHub's dispatch starts
REPOSITORY = BuilderRepository(
    name="biosimulations/compose-builder",
    repository_id="874512",
    owner_id="54331",
    workflow=".github/workflows/build.yml",
    approved_workflow_shas=frozenset({APPROVED}),
    audience="https://compose.example.org",
)
#: a role's private builder repository (docs/plan-builder-versions.md, "Private entries"): in its entries'
#: organization, so another owner, running the public one's workflow
ROLE_REPOSITORY = BuilderRepository(
    name="vivarium-collective/compose-builder-v2ecoli",
    repository_id="905123",
    owner_id="77001",
    workflow=REPOSITORY.workflow,
    approved_workflow_shas=REPOSITORY.approved_workflow_shas,
    audience=REPOSITORY.audience,
    role="repo-v2ecoli",
)
#: that role's repository as `builder_role_repositories` names it
ROLE_ENTRY: dict[str, str] = {
    "role": "repo-v2ecoli",
    "repository": "vivarium-collective/compose-builder-v2ecoli",
    "repository_id": "905123",
    "owner_id": "77001",
}
#: the settings of that builder repository, whole
WHOLE: dict[str, Any] = {
    "builder_repository": "biosimulations/compose-builder",
    "builder_repository_id": "874512",
    "builder_repository_owner_id": "54331",
    "builder_workflow_shas": f"{APPROVED}, {OTHER_COMMIT}",
    "builder_audience": "https://compose.example.org/",
    "builder_app_id": "1024512",
    # a role's builds are converted from their artifacts: the fetch image and the service user's passwd ConfigMap
    "build_k8s_artifact_image": "ghcr.io/biosimulations/compose-api:0.7.130",
    "build_k8s_accounts_configmap": "compose-api-accounts",
}
OWNER, NAME = REPOSITORY.name.split("/")
HTML_URL = f"https://github.com/{REPOSITORY.name}/actions/runs/{RUN}"
DOCUMENTED = {
    "workflow_run_id": int(RUN),
    "run_url": f"https://api.github.com/repos/{REPOSITORY.name}/actions/runs/{RUN}",
    "html_url": HTML_URL,
}


class FakeGitHubActions(FakeAuth0):
    """GitHub's OIDC issuer for the builder repository's trusted jobs: its keys, served as JWKS, and its tokens."""

    def token(self, kid: str = "key-1", signing_key: rsa.RSAPrivateKey | None = None, **claim_overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "jti": "example-id",
            "sub": "repo:biosimulations/compose-builder:ref:refs/heads/main",
            "aud": REPOSITORY.audience_of("fetch"),
            "ref": "refs/heads/main",
            "sha": APPROVED,
            "repository": "biosimulations/compose-builder",
            "repository_owner": "biosimulations",
            "repository_id": "874512",
            "repository_owner_id": "54331",
            "repository_visibility": "public",
            "run_id": RUN,
            "run_number": "10",
            "run_attempt": "1",
            "runner_environment": "github-hosted",
            "actor": "compose-api-builder[bot]",
            "workflow": "build",
            "workflow_ref": "biosimulations/compose-builder/.github/workflows/build.yml@refs/heads/main",
            "workflow_sha": APPROVED,
            "event_name": "workflow_dispatch",
            "ref_type": "branch",
            "iss": GITHUB_ACTIONS_ISSUER,
            "nbf": now - 5,
            "iat": now,
            "exp": now + 300,
        }
        claims.update(claim_overrides)
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(claims, signing_key or self.keys[kid], algorithm="RS256", headers={"kid": kid})


@pytest.fixture
def github_actions() -> FakeGitHubActions:
    return FakeGitHubActions()


def _verifiers(github_actions: FakeGitHubActions, *repositories: BuilderRepository) -> BuilderVerifiers:
    """The repositories' verifiers, their keys fetched from the stand-in for GitHub's key server."""
    jwks = JwksCache(GITHUB_ACTIONS_JWKS, transport=httpx.MockTransport(github_actions.handle_jwks))
    return BuilderVerifiers(repositories, jwks)


@pytest_asyncio.fixture
async def builder_verifier(github_actions: FakeGitHubActions) -> AsyncGenerator[BuilderVerifiers]:
    """The builder repository's verifier: the public one alone, no role's (`builder_role_repositories` empty)."""
    verifier = _verifiers(github_actions, REPOSITORY)
    yield verifier
    await verifier.aclose()


@pytest.fixture
def builder_repository(builder_verifier: BuilderVerifiers) -> Iterator[None]:
    """The app checks builder jobs' tokens with ``builder_verifier``."""
    app.dependency_overrides[get_builder_verifier] = lambda: builder_verifier
    yield
    app.dependency_overrides.pop(get_builder_verifier, None)


@pytest_asyncio.fixture
async def role_builder_repository(github_actions: FakeGitHubActions) -> AsyncGenerator[None]:
    """The app checks builder jobs' tokens of the public builder repository and of ``ROLE_REPOSITORY``."""
    verifier = _verifiers(github_actions, REPOSITORY, ROLE_REPOSITORY)
    app.dependency_overrides[get_builder_verifier] = lambda: verifier
    yield
    app.dependency_overrides.pop(get_builder_verifier, None)
    await verifier.aclose()


def role_claims(**claims: Any) -> dict[str, Any]:
    """The claims that make a `FakeGitHubActions` token one of ``ROLE_REPOSITORY``'s trusted jobs, a private
    repository's (``claims`` over them)."""
    return {
        "repository": ROLE_REPOSITORY.name,
        "repository_owner": ROLE_REPOSITORY.name.split("/")[0],
        "repository_id": ROLE_REPOSITORY.repository_id,
        "repository_owner_id": ROLE_REPOSITORY.owner_id,
        "repository_visibility": "private",
        "sub": f"repo:{ROLE_REPOSITORY.name}:ref:refs/heads/main",
        "workflow_ref": ROLE_REPOSITORY.workflow_ref,
        **claims,
    }


@dataclass
class FakeBuilderGitHub(FakeGitHub):
    """GitHub as the builder App sees it: its token minted as `FakeGitHub` mints one (each App JWT it was sent kept in
    ``app_jwts``), then the dispatch, answered with ``answer`` (status, body; None for no body) when it carries that
    token, and a run, by its id, answered with ``runs``' (status, body; 404 for a run not there) when it does, the
    repository it was asked of kept in ``asked_of``. A run's jobs, by its id, in ``jobs`` (each with its `run_attempt`),
    are listed as GitHub lists them (`GET .../runs/{id}/jobs`: the latest attempt's alone unless `filter=all`, a page at
    a time); ``runs`` answers in their place for a run in both."""

    answer: tuple[int, Any] = (200, DOCUMENTED)
    dispatched: list[tuple[str, httpx.Headers, Any]] = field(default_factory=list)
    app_jwts: list[str] = field(default_factory=list)
    runs: dict[str, tuple[int, Any]] = field(default_factory=dict)
    asked: list[tuple[str, httpx.Headers]] = field(default_factory=list)
    asked_of: list[str] = field(default_factory=list)
    jobs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: each run asked to be cancelled (`POST .../runs/{id}/cancel`), with the token it was asked with; answered 202
    #: (GitHub's "Accepted"), or with ``cancel_answer``
    cancelled: list[tuple[str, str]] = field(default_factory=list)
    cancel_answer: int = 202
    #: the workflow's runs, as `GET .../actions/workflows/{file}/runs` lists them (each with `event`, `created_at`,
    #: `display_title`, `id`, `html_url`), filtered by its `event` and `created` (`>=` an ISO time) as GitHub does;
    #: each listing's query kept in ``run_lists``
    workflow_runs: list[dict[str, Any]] = field(default_factory=list)
    run_lists: list[dict[str, str]] = field(default_factory=list)
    #: when set, the token an `actions: write` mint gives (others give `TOKEN`): a run's cancelling then needs it, and
    #: its description and jobs need `TOKEN`, as GitHub refuses a read-only token a write and the reverse is the test's
    write_token: str | None = None
    #: a repository's description, by name, in place of the one its settings give (`described`)
    repositories: dict[str, tuple[int, Any]] = field(default_factory=dict)

    @staticmethod
    def described(name: str) -> tuple[int, Any]:
        """A configured builder repository as GitHub describes it, by the ids and visibility its settings give."""
        for repository in BuilderRepository.all_of(get_settings()):
            if repository.name == name:
                body = {"id": int(repository.repository_id), "owner": {"id": int(repository.owner_id)}}
                return 200, {**body, "private": repository.role is not None}
        return 404, {"message": "Not Found"}

    def listed(self, run: str, params: httpx.QueryParams) -> dict[str, Any]:
        """A run's jobs as GitHub lists them, for ``params`` (docs.github.com, rest/actions/workflow-jobs: `filter`
        latest by default, `per_page` at most 100 and 30 by default, `page` from 1)."""
        jobs = self.jobs[run]
        if params.get("filter", "latest") == "latest":
            latest = max((job["run_attempt"] for job in jobs), default=1)
            jobs = [job for job in jobs if job["run_attempt"] == latest]
        per_page, page = min(int(params.get("per_page", 30)), 100), int(params.get("page", 1))
        return {"total_count": len(jobs), "jobs": jobs[(page - 1) * per_page : page * per_page]}

    def of_run(self, request: httpx.Request, repository: str, run: str) -> httpx.Response:
        """A run's description, its jobs (`listed`), or its cancelling (`POST .../cancel`)."""
        self.asked_of.append(repository)
        if request.method == "POST":
            self.cancelled.append((run.removesuffix("/cancel"), request.headers["authorization"]))
        else:
            self.asked.append((run, request.headers))
        needed = self.write_token if request.method == "POST" and self.write_token else TOKEN
        if request.headers["authorization"] != f"Bearer {needed}":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if request.method == "POST":
            return httpx.Response(self.cancel_answer, json={})
        if run not in self.runs and run.removesuffix("/jobs") in self.jobs:
            return httpx.Response(200, json=self.listed(run.removesuffix("/jobs"), request.url.params))
        status, body = self.runs.get(run, (404, {"message": "Not Found"}))
        if isinstance(body, bytes):  # an answer that is not JSON
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    def runs_listed(self, request: httpx.Request) -> httpx.Response:
        """The workflow's runs (`workflow_runs`) as GitHub lists them for the request's `event`, `created` (`>=from`, or
        `from..to`, both ends included, ISO times as GitHub compares them) and page (`per_page` at most 100)."""
        params = dict(request.url.params)
        self.run_lists.append(params)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        created = params.get("created", "")
        start, _, end = created.removeprefix(">=").partition("..")
        runs = [
            run
            for run in self.workflow_runs
            if run["event"] == params.get("event", run["event"])
            and (not start or run["created_at"] >= start)
            and (not end or run["created_at"] <= end)
        ]
        per_page, page = min(int(params.get("per_page", 30)), 100), int(params.get("page", 1))
        listed = runs[(page - 1) * per_page : page * per_page]
        return httpx.Response(200, json={"total_count": len(runs), "workflow_runs": listed})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/actions/workflows/" in request.url.path and request.url.path.endswith("/runs"):
            return self.runs_listed(request)
        if self.write_token and request.method == "POST" and request.url.path.endswith("/access_tokens"):
            asked = json.loads(request.content)
            if asked.get("permissions") == {"actions": "write"}:
                self.minted.append(asked)
                return httpx.Response(201, json={"token": self.write_token, "expires_at": "2099-01-01T00:00:00Z"})
        repository, _, run = request.url.path.removeprefix("/repos/").partition("/actions/runs/")
        if request.method == "GET" and not run and repository.count("/") == 1:
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return httpx.Response(401, json={"message": "Bad credentials"})
            status, body = self.repositories.get(repository) or self.described(repository)
            return httpx.Response(status, json=body)
        if run and request.method in ("GET", "POST"):
            return self.of_run(request, repository, run)
        if "authorization" in request.headers and not request.url.path.endswith("/dispatches"):
            self.app_jwts.append(request.headers["authorization"].removeprefix("Bearer "))
        if request.method == "POST" and request.url.path.endswith("/dispatches"):
            self.dispatched.append((request.url.path, request.headers, json.loads(request.content)))
            if request.headers["authorization"] != f"Bearer {TOKEN}":
                return httpx.Response(401, json={"message": "Bad credentials"})
            status, body = self.answer
            return httpx.Response(status) if body is None else httpx.Response(status, json=body)
        return super().handle(request)


@pytest.fixture
def pulls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[EnvironmentVersion, SimulatorVersion]]:
    """The pulls a taken report starts (`lifecycle.build_version`), recorded instead of made."""
    started: list[tuple[EnvironmentVersion, SimulatorVersion]] = []

    async def pull(version: EnvironmentVersion, simulator: SimulatorVersion) -> None:
        started.append((version, simulator))

    monkeypatch.setattr(lifecycle, "build_version", pull)
    return started


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Each read-back started, by reader and version: the in-cluster Jobs that run an image to read it, and the
    reading of what a build left; each reads something."""
    started: list[tuple[str, int]] = []

    def reader(name: str) -> Any:
        async def reads(database_service: object, version: EnvironmentVersion) -> bool:
            started.append((name, version.database_id))
            return True

        return reads

    for name in ("inspect_prebuilt_version", "inspect_shared_version", "record_contents"):
        monkeypatch.setattr(lifecycle, name, reader(name))
    return started


@pytest.fixture
def builder_github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBuilderGitHub]:
    """The builder repository's settings, whole, and its App, installed on the builder repository alone, its key on
    disk where the service reads it. The App that reads private repositories is configured too, with its own key, as
    in production: GitHub here takes only the builder App's JWT. The describe script a dispatch puts in the run's
    read-back is GitHub's too (`build_k8s.describe_script`): `DESCRIBE`."""

    async def describe_script() -> str:
        return DESCRIBE

    def app_key(name: str) -> tuple[rsa.RSAPrivateKey, Path]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = tmp_path / f"{name}.pem"
        encoding, private = serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8
        path.write_bytes(key.private_bytes(encoding, private, serialization.NoEncryption()))
        return key, path

    builder_key, builder_key_file = app_key("builder-app")
    _, github_app_key_file = app_key("github-app")
    fake = FakeBuilderGitHub(builder_key, {OWNER: {NAME}}, app_id=WHOLE["builder_app_id"])
    monkeypatch.setattr(builder, "transport", httpx.MockTransport(fake.handle))
    monkeypatch.setattr(build_k8s, "describe_script", describe_script)
    settings = {
        **WHOLE,
        "builder_app_key_file": str(builder_key_file),
        "github_app_id": APP_ID,
        "github_app_key_file": str(github_app_key_file),
    }
    with override_settings(**settings):
        yield fake


async def stamp_builder_record(database_service: DatabaseServiceSQL, version_id: int, record: dict[str, Any]) -> None:
    """Give a version a builder record as it stands now, whatever its state, for a test that starts from a builder
    version past its dispatch (`building`, as its run's report leaves it) or from another record than its dispatch's:
    `set_builder_run` itself keeps only a resolving version's first run."""
    environments_db = database_service.get_environments_db()
    assert isinstance(environments_db, EnvironmentsORMExecutor)
    async with environments_db.async_session_maker() as session, session.begin():
        version = await session.get(ORMEnvironmentVersion, version_id)
        assert version is not None
        version.spec = {**(version.spec or {}), "builder": record}
