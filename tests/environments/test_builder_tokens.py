"""A builder run's word (docs/plan-builder-versions.md, B5): only a token GitHub signed for a trusted job of the
approved builder workflow, at main, started by a dispatch, addressed to the endpoint it is used at. The stand-in signs
tokens shaped as GitHub's example (docs.github.com, actions/concepts/security/openid-connect: ids and run numbers are
strings); every claim checked here is in GitHub's live `claims_supported`
(token.actions.githubusercontent.com/.well-known/openid-configuration, read 2026-12-04)."""

import json
import time
from collections.abc import AsyncGenerator
from typing import Any

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from compose_api.authentication import JWT_LEEWAY_SECONDS, AuthenticationError, JwksCache
from compose_api.config import BuilderRoleRepository, Settings, get_settings, override_settings
from compose_api.dependencies import (
    get_data_service,
    get_database_service,
    get_deployment_id,
    get_job_monitor,
    get_postgres_engine,
    get_simulation_service,
    get_submission_worker,
    set_data_service,
    set_deployment_id,
    set_simulation_service,
    shutdown_standalone,
)
from compose_api.environments.builder_tokens import (
    GITHUB_ACTIONS_ISSUER,
    GITHUB_ACTIONS_JWKS,
    BuilderRepository,
    BuilderTokenVerifier,
    BuilderVerifiers,
    RunWord,
    aclose_builder_verifiers,
    get_builder_verifier,
)
from tests.fixtures.builder_fixtures import (
    APPROVED,
    OTHER_COMMIT,
    REPOSITORY,
    ROLE_ENTRY,
    ROLE_REPOSITORY,
    WHOLE,
    FakeGitHubActions,
    role_claims,
)


@pytest_asyncio.fixture
async def verifier(github_actions: FakeGitHubActions) -> AsyncGenerator[BuilderTokenVerifier]:
    jwks = JwksCache(GITHUB_ACTIONS_JWKS, transport=httpx.MockTransport(github_actions.handle_jwks))
    verifier = BuilderTokenVerifier(REPOSITORY, jwks)
    yield verifier
    await verifier.aclose()


WORKFLOW_REF = "biosimulations/compose-builder/.github/workflows/build.yml@refs/heads/main"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_claims",
    [
        {},  # GitHub documents job_workflow_ref only for a reusable workflow's jobs
        {"job_workflow_ref": WORKFLOW_REF, "job_workflow_sha": APPROVED},  # or an ordinary job names its own
    ],
)
async def test_a_trusted_jobs_token_names_its_run(
    github_actions: FakeGitHubActions, verifier: BuilderTokenVerifier, job_claims: dict[str, Any]
) -> None:
    word = await verifier.verify(github_actions.token(**job_claims), "fetch")
    assert word == RunWord(REPOSITORY, run_id="13801234567", run_attempt="1", workflow_sha=APPROVED)
    report = github_actions.token(aud=REPOSITORY.audience_of("report"), run_attempt="2", **job_claims)
    assert (await verifier.verify(report, "report")).run_attempt == "2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claims", "endpoint", "category"),
    [
        ({"repository_id": "874513"}, "fetch", "other_repository"),  # a repository that took the name
        ({"repository_owner_id": "999"}, "fetch", "other_repository"),
        (  # the workflow as edited on another branch
            {"workflow_ref": "biosimulations/compose-builder/.github/workflows/build.yml@refs/heads/try-this"},
            "fetch",
            "other_workflow",
        ),
        (  # another workflow of the repository
            {"workflow_ref": "biosimulations/compose-builder/.github/workflows/other.yml@refs/heads/main"},
            "fetch",
            "other_workflow",
        ),
        (  # the repository under another name: renamed or transferred, the settings must follow
            {"workflow_ref": "someone-else/compose-builder/.github/workflows/build.yml@refs/heads/main"},
            "fetch",
            "other_workflow",
        ),
        ({"workflow_sha": OTHER_COMMIT}, "fetch", "unapproved_workflow"),  # main moved past what was approved
        ({"event_name": "push"}, "fetch", "not_dispatched"),
        ({"event_name": "workflow_run"}, "fetch", "not_dispatched"),
        ({"runner_environment": "self-hosted"}, "fetch", "self_hosted_runner"),  # a machine that may outlive the job
        (
            {"runner_environment": "self-hosted", "aud": REPOSITORY.audience_of("report")},
            "report",
            "self_hosted_runner",
        ),
        (  # a job of a reusable workflow the approved one calls: the caller's claims, another workflow's steps
            {"job_workflow_ref": "biosimulations/compose-builder/.github/workflows/steps.yml@refs/heads/main"},
            "fetch",
            "reusable_workflow",
        ),
        (
            {
                "job_workflow_ref": "someone/actions/.github/workflows/build.yml@refs/heads/main",
                "job_workflow_sha": "3" * 40,
            },
            "fetch",
            "reusable_workflow",
        ),
        ({"job_workflow_ref": WORKFLOW_REF, "job_workflow_sha": OTHER_COMMIT}, "fetch", "reusable_workflow"),
        ({}, "report", "invalid_audience"),  # a fetch token cannot report
        ({}, "failure", "invalid_audience"),  # nor say its run failed
        ({"aud": REPOSITORY.audience_of("report")}, "failure", "invalid_audience"),  # nor can a report token
        ({"aud": "https://github.com/biosimulations"}, "fetch", "invalid_audience"),  # GitHub's default audience
        ({"aud": [REPOSITORY.audience_of("fetch"), REPOSITORY.audience_of("report")]}, "fetch", "invalid_audience"),
        ({"aud": [REPOSITORY.audience_of("fetch"), REPOSITORY.audience_of("report")]}, "report", "invalid_audience"),
        ({"aud": [REPOSITORY.audience_of("report"), "https://x.example"]}, "report", "invalid_audience"),
        ({"iss": f"{GITHUB_ACTIONS_ISSUER}/some-enterprise"}, "fetch", "invalid_issuer"),
        ({"repository_id": 874512}, "fetch", "malformed_claim"),  # GitHub's ids are strings
        ({"run_attempt": ""}, "fetch", "malformed_claim"),
    ],
)
async def test_any_other_token_is_refused(
    github_actions: FakeGitHubActions,
    verifier: BuilderTokenVerifier,
    claims: dict[str, Any],
    endpoint: str,
    category: str,
) -> None:
    with pytest.raises(AuthenticationError) as refused:
        await verifier.verify(github_actions.token(**claims), endpoint)  # type: ignore[arg-type]
    assert refused.value.category == category


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim",
    # every claim the word rests on, named here rather than read from the module, so dropping one there fails here
    [
        "exp",
        "iat",
        "repository_id",
        "repository_owner_id",
        "workflow_ref",
        "workflow_sha",
        "event_name",
        "run_id",
        "run_attempt",
        "runner_environment",
    ],
)
async def test_a_token_without_a_claim_the_word_rests_on_is_refused(
    github_actions: FakeGitHubActions, verifier: BuilderTokenVerifier, claim: str
) -> None:
    with pytest.raises(AuthenticationError) as refused:
        await verifier.verify(github_actions.token(**dict[str, Any]({claim: None})), "fetch")
    assert refused.value.category == "missing_claim"


@pytest.mark.asyncio
async def test_a_tokens_times_hold_with_the_services_leeway(
    github_actions: FakeGitHubActions, verifier: BuilderTokenVerifier
) -> None:
    now = int(time.time())
    late = github_actions.token(exp=now - JWT_LEEWAY_SECONDS // 2)
    assert (await verifier.verify(late, "fetch")).run_id == "13801234567"  # expired within the leeway: still taken
    cases: list[tuple[dict[str, Any], str]] = [
        ({"exp": now - JWT_LEEWAY_SECONDS - 30}, "token_expired"),
        ({"iat": now + 3600}, "invalid_token"),  # issued in the future
        ({"nbf": now + 3600}, "invalid_token"),  # not valid yet
    ]
    for claims, category in cases:
        with pytest.raises(AuthenticationError) as refused:
            await verifier.verify(github_actions.token(**claims), "fetch")
        assert refused.value.category == category, claims


@pytest.mark.asyncio
async def test_only_githubs_own_keys_sign(github_actions: FakeGitHubActions, verifier: BuilderTokenVerifier) -> None:
    forger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AuthenticationError) as same_kid:
        await verifier.verify(github_actions.token(signing_key=forger), "fetch")
    assert same_kid.value.category == "invalid_signature"
    with pytest.raises(AuthenticationError) as unknown:
        await verifier.verify(github_actions.token(kid="key-2", signing_key=forger), "fetch")
    assert unknown.value.category == "unknown_kid"
    no_kid = jwt.encode({"iss": GITHUB_ACTIONS_ISSUER}, github_actions.keys["key-1"], algorithm="RS256")
    with pytest.raises(AuthenticationError) as unnamed:
        await verifier.verify(no_kid, "fetch")
    assert unnamed.value.category == "missing_kid"
    symmetric = jwt.encode(
        {"iss": GITHUB_ACTIONS_ISSUER}, "a shared secret, at least thirty-two bytes long", algorithm="HS256"
    )
    with pytest.raises(AuthenticationError) as hmac:
        await verifier.verify(symmetric, "fetch")
    assert hmac.value.category == "unsupported_algorithm"


def test_the_settings_name_one_whole_builder_repository_or_none() -> None:
    assert BuilderRepository.of(Settings()) is None  # the default: no builder versions
    repository = BuilderRepository.of(Settings(**WHOLE))
    assert repository is not None
    assert repository.workflow_ref == WORKFLOW_REF
    assert repository.approved_workflow_shas == {APPROVED, OTHER_COMMIT}
    assert repository.audience_of("report") == "https://compose.example.org/builder/report"
    assert repository.audience_of("failure") == "https://compose.example.org/builder/failure"
    other = BuilderRepository.of(Settings(**WHOLE, builder_workflow=".github/workflows/build-environment.yaml"))
    assert other is not None and other.workflow_ref.endswith(
        "/.github/workflows/build-environment.yaml@refs/heads/main"
    )


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"builder_repository_id": ""}, "BUILDER_REPOSITORY_ID must be"),
        ({"builder_workflow_shas": ""}, "BUILDER_WORKFLOW_SHAS must be"),
        ({"builder_audience": " "}, "BUILDER_AUDIENCE must be"),
        ({"builder_app_id": ""}, "BUILDER_APP_ID must be"),  # the workflow could not be started
        ({"builder_app_key_file": ""}, "BUILDER_APP_KEY_FILE must be"),
        ({"github_app_id": WHOLE["builder_app_id"]}, "an App of its own"),  # the private repositories' App
        ({"builder_repository": "compose-builder"}, "owner/name"),
        ({"builder_repository_owner_id": "biosimulations"}, "numeric ids"),
        ({"builder_repository_id": "0874512"}, "numeric ids"),  # GitHub's ids have no leading zero
        ({"builder_repository_id": "١٢٣"}, "numeric ids"),  # digits, to str.isdigit, but not GitHub's
        ({"builder_repository_owner_id": "¹²"}, "numeric ids"),
        ({"builder_workflow_shas": "main"}, "full commit SHAs"),
        ({"builder_workflow_shas": f"{APPROVED},"}, "full commit SHAs"),
        ({"builder_workflow_shas": APPROVED.replace("1", "A")}, "full commit SHAs"),  # GitHub's are lowercase
        ({"builder_workflow_shas": "1" * 7}, "full commit SHAs"),  # a short SHA matches no token
        ({"builder_workflow_shas": "1" * 39}, "full commit SHAs"),
        ({"builder_workflow": ""}, "workflow file's path"),
        ({"builder_workflow": "./.github/workflows/build.yml"}, "workflow file's path"),
        ({"builder_workflow": "/.github/workflows/build.yml"}, "workflow file's path"),
        ({"builder_workflow": ".github/workflows/build.yml@refs/heads/x"}, "workflow file's path"),
        ({"builder_workflow": ".github/workflows/ci/build.yml"}, "workflow file's path"),  # GitHub reads no subfolder
        ({"builder_workflow": "build.yml"}, "workflow file's path"),
    ],
)
def test_a_partial_builder_repository_fails_at_startup(change: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(**{**WHOLE, **change})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(
            (name, value)
            for name, value in WHOLE.items()
            if name != "builder_repository" and not name.startswith("build_k8s")
        ),
        ("builder_workflow", "b.yml"),
        ("builder_app_key_file", "/run/secrets/other/private-key.pem"),
        ("builder_role_repositories", [ROLE_ENTRY]),  # a role's repository runs the public one's workflow
    ],
)
def test_builder_settings_without_the_repository_fail_at_startup(name: str, value: str) -> None:
    """Rather than leave builder versions off without a word when it is the repository's name that is missing."""
    with pytest.raises(ValidationError, match=f"{name.upper()} given without BUILDER_REPOSITORY"):
        Settings(**dict[str, Any]({name: value}))


@pytest.mark.asyncio
async def test_the_service_keeps_one_verifier_per_configured_repository_until_closed() -> None:
    """`get_builder_verifier` reads the settings at use: none without a builder repository, else one verifier per
    configuration, so its keys are fetched once for every request; `aclose_builder_verifiers` closes and drops each."""
    assert get_builder_verifier() is None  # the default settings: no builder versions
    try:
        with override_settings(**WHOLE):
            verifier = get_builder_verifier()
            assert verifier is not None and verifier.repositories == (BuilderRepository.of(get_settings()),)
            assert get_builder_verifier() is verifier
        with override_settings(**{**WHOLE, "builder_audience": "https://other.example.org/"}):
            other = get_builder_verifier()
            assert other is not None and other is not verifier
            assert other.repositories[0].audience_of("fetch") == "https://other.example.org/builder/fetch"
        await aclose_builder_verifiers()
        assert verifier._jwks._client.is_closed and other._jwks._client.is_closed
        with override_settings(**WHOLE):
            anew = get_builder_verifier()
            assert anew is not None and anew is not verifier and not anew._jwks._client.is_closed
    finally:
        await aclose_builder_verifiers()


@pytest.mark.asyncio
async def test_the_services_shutdown_closes_the_builder_verifiers() -> None:
    """`shutdown_standalone`, the service's shutdown, closes them as it does the sign-in verifiers."""
    # nothing else of the service is up in this test, so shutdown has only the verifiers to close; it also clears
    # these three, which are put back for the tests after this one
    assert get_postgres_engine() is None and get_database_service() is None
    assert get_submission_worker() is None and get_job_monitor() is None
    deployment_id, simulation_service, data_service = get_deployment_id(), get_simulation_service(), get_data_service()
    with override_settings(**WHOLE):
        verifier = get_builder_verifier()
    assert verifier is not None
    try:
        await shutdown_standalone()
        closed = verifier._jwks._client.is_closed  # read before the clean-up below, which would close it too
    finally:
        set_deployment_id(deployment_id)
        set_simulation_service(simulation_service)
        set_data_service(data_service)
        await aclose_builder_verifiers()
    assert closed


# --- a role's private builder repository (docs/plan-builder-versions.md, "Private entries") --------------------------


@pytest_asyncio.fixture
async def verifiers(github_actions: FakeGitHubActions) -> AsyncGenerator[BuilderVerifiers]:
    jwks = JwksCache(GITHUB_ACTIONS_JWKS, transport=httpx.MockTransport(github_actions.handle_jwks))
    verifiers = BuilderVerifiers((REPOSITORY, ROLE_REPOSITORY), jwks)
    yield verifiers
    await verifiers.aclose()


@pytest.mark.asyncio
async def test_each_repositorys_token_names_a_run_of_its_own_repository(
    github_actions: FakeGitHubActions, verifiers: BuilderVerifiers
) -> None:
    """A token is checked by the repository its signed id names: the public one's as before, a role's as that role's
    run, with one fetch of GitHub's keys for both."""
    public = await verifiers.verify(github_actions.token(), "fetch")
    assert public == RunWord(REPOSITORY, run_id="13801234567", run_attempt="1", workflow_sha=APPROVED)
    role = await verifiers.verify(github_actions.token(**role_claims()), "fetch")
    assert role == RunWord(ROLE_REPOSITORY, run_id="13801234567", run_attempt="1", workflow_sha=APPROVED)
    assert github_actions.jwks_requests == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claims", "category"),
    [
        (role_claims(repository_visibility="public"), "not_private"),  # made public: its runs show the role's code
        (role_claims(repository_visibility="internal"), "not_private"),
        (role_claims(repository_visibility=None), "not_private"),  # a token that does not say
        (role_claims(repository_owner_id=REPOSITORY.owner_id), "other_repository"),  # the role's id, another owner
        # the role's id, the public repository's workflow: each repository's tokens name its own
        (role_claims(workflow_ref=REPOSITORY.workflow_ref), "other_workflow"),
        (role_claims(repository_id="905124"), "other_repository"),  # a repository neither is
        (role_claims(workflow_sha=OTHER_COMMIT), "unapproved_workflow"),
        (role_claims(event_name="push"), "not_dispatched"),
        (role_claims(repository_id=905123), "malformed_claim"),  # GitHub's ids are strings
    ],
)
async def test_a_role_repositorys_token_is_taken_only_from_it_and_only_while_it_is_private(
    github_actions: FakeGitHubActions, verifiers: BuilderVerifiers, claims: dict[str, Any], category: str
) -> None:
    with pytest.raises(AuthenticationError) as refused:
        await verifiers.verify(github_actions.token(**claims), "fetch")
    assert refused.value.category == category


@pytest.mark.asyncio
async def test_a_tokens_repository_is_picked_only_once_github_signed_it(
    github_actions: FakeGitHubActions, verifiers: BuilderVerifiers
) -> None:
    """An unsigned claim picks no repository: a role's token signed by another key, or addressed to another endpoint,
    is refused as any such token is."""
    forger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for token, endpoint, category in [
        (github_actions.token(signing_key=forger, **role_claims()), "fetch", "invalid_signature"),
        (github_actions.token(**role_claims()), "report", "invalid_audience"),
    ]:
        with pytest.raises(AuthenticationError) as refused:
            await verifiers.verify(token, endpoint)  # type: ignore[arg-type]
        assert refused.value.category == category


@pytest.mark.asyncio
async def test_with_no_role_repository_a_roles_token_is_refused(github_actions: FakeGitHubActions) -> None:
    """The public repository's verifiers alone (`builder_role_repositories` empty, the default): a role's token names
    a repository not among them, and is refused, as before."""
    jwks = JwksCache(GITHUB_ACTIONS_JWKS, transport=httpx.MockTransport(github_actions.handle_jwks))
    verifiers = BuilderVerifiers((REPOSITORY,), jwks)
    try:
        with pytest.raises(AuthenticationError) as refused:
            await verifiers.verify(github_actions.token(**role_claims()), "fetch")
        assert refused.value.category == "other_repository"
    finally:
        await verifiers.aclose()


def test_the_settings_name_each_roles_repository_beside_the_public_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """As the deployment gives it, a JSON list: each role's repository by its own name and ids, running the public
    one's workflow, at the commits it approved, under its audience."""
    assert BuilderRepository.all_of(Settings()) == ()  # the default: no builder versions
    public = BuilderRepository.of(Settings(**WHOLE))
    assert public is not None and BuilderRepository.all_of(Settings(**WHOLE)) == (public,)
    for name, value in WHOLE.items():
        monkeypatch.setenv(name.upper(), value)
    monkeypatch.setenv("BUILDER_ROLE_REPOSITORIES", json.dumps([ROLE_ENTRY]))
    monkeypatch.setenv("BUILD_BACKEND", "k8s")
    assert BuilderRepository.all_of(Settings()) == (
        public,
        BuilderRepository(
            name=ROLE_REPOSITORY.name,
            repository_id=ROLE_REPOSITORY.repository_id,
            owner_id=ROLE_REPOSITORY.owner_id,
            workflow=public.workflow,
            approved_workflow_shas=public.approved_workflow_shas,
            audience=public.audience,
            role=ROLE_REPOSITORY.role,
        ),
    )


OTHER_ROLE = {
    "role": "repo-other",
    "repository": "other-lab/compose-builder-other",
    "repository_id": "905200",
    "owner_id": "77002",
}


@pytest.mark.parametrize(
    ("entries", "match"),
    [
        ([{**ROLE_ENTRY, "role": "user"}], "never empty or 'user'"),  # every signed-in caller holds it
        ([{**ROLE_ENTRY, "role": ""}], "never empty"),
        ([{**ROLE_ENTRY, "role": " repo-v2ecoli"}], "as spelled"),  # would match no role as held
        ([{**ROLE_ENTRY, "repository": "compose-builder-v2ecoli"}], "owner/name"),
        ([{**ROLE_ENTRY, "repository": "vivarium-collective/a b"}], "owner/name"),
        ([{**ROLE_ENTRY, "repository_id": "0905123"}], "numeric ids"),
        ([{**ROLE_ENTRY, "owner_id": "vivarium-collective"}], "numeric ids"),
        ([{**ROLE_ENTRY, "repository_id": "١٢٣"}], "numeric ids"),
        ([ROLE_ENTRY, {**OTHER_ROLE, "role": ROLE_ENTRY["role"]}], "names role 'repo-v2ecoli' twice"),
        ([ROLE_ENTRY, {**OTHER_ROLE, "repository": ROLE_ENTRY["repository"].upper()}], "named twice"),
        ([ROLE_ENTRY, {**OTHER_ROLE, "repository_id": ROLE_ENTRY["repository_id"]}], "named twice"),
        ([{**ROLE_ENTRY, "repository": WHOLE["builder_repository"]}], "is BUILDER_REPOSITORY"),
        ([{**ROLE_ENTRY, "repository_id": WHOLE["builder_repository_id"]}], "is BUILDER_REPOSITORY"),
        ([{**ROLE_ENTRY, "workflow": ".github/workflows/other.yml"}], "Extra inputs"),  # the public one's runs
        ([{key: v for key, v in ROLE_ENTRY.items() if key != "owner_id"}], "owner_id"),
        ([{**ROLE_ENTRY, "repository_id": 905123}], "valid string"),  # as GitHub's tokens spell it
    ],
)
def test_a_role_repository_that_is_not_one_roles_own_fails_at_startup(entries: list[Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        Settings(**WHOLE, build_backend="k8s", builder_role_repositories=entries)


def test_two_roles_each_with_its_own_repository_start() -> None:
    settings = Settings(
        **WHOLE,
        build_backend="k8s",
        builder_role_repositories=[BuilderRoleRepository(**r) for r in (ROLE_ENTRY, OTHER_ROLE)],
    )
    assert [r.role for r in BuilderRepository.all_of(settings)] == [None, "repo-v2ecoli", "repo-other"]
