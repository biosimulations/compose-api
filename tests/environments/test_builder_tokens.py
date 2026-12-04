"""A builder run's word (docs/plan-builder-versions.md, B5): only a token GitHub signed for a trusted job of the
approved builder workflow, at main, started by a dispatch, addressed to the endpoint it is used at. The stand-in signs
tokens shaped as GitHub's example (docs.github.com, actions/concepts/security/openid-connect: ids and run numbers are
strings); every claim checked here is in GitHub's live `claims_supported`
(token.actions.githubusercontent.com/.well-known/openid-configuration, read 2026-12-04)."""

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
from compose_api.config import Settings, get_settings, override_settings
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
    RunWord,
    aclose_builder_verifiers,
    get_builder_verifier,
)
from tests.fixtures.auth_fixtures import FakeAuth0

APPROVED = "1" * 40
OTHER_COMMIT = "2" * 40
REPOSITORY = BuilderRepository(
    name="biosimulations/compose-builder",
    repository_id="874512",
    owner_id="54331",
    workflow=".github/workflows/build.yml",
    approved_workflow_shas=frozenset({APPROVED}),
    audience="https://compose.example.org",
)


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
            "run_id": "13801234567",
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
def github() -> FakeGitHubActions:
    return FakeGitHubActions()


@pytest_asyncio.fixture
async def verifier(github: FakeGitHubActions) -> AsyncGenerator[BuilderTokenVerifier]:
    jwks = JwksCache(GITHUB_ACTIONS_JWKS, transport=httpx.MockTransport(github.handle_jwks))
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
    github: FakeGitHubActions, verifier: BuilderTokenVerifier, job_claims: dict[str, Any]
) -> None:
    word = await verifier.verify(github.token(**job_claims), "fetch")
    assert word == RunWord(run_id="13801234567", run_attempt="1", workflow_sha=APPROVED)
    report = github.token(aud=REPOSITORY.audience_of("report"), run_attempt="2", **job_claims)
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
    github: FakeGitHubActions,
    verifier: BuilderTokenVerifier,
    claims: dict[str, Any],
    endpoint: str,
    category: str,
) -> None:
    with pytest.raises(AuthenticationError) as refused:
        await verifier.verify(github.token(**claims), endpoint)  # type: ignore[arg-type]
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
    ],
)
async def test_a_token_without_a_claim_the_word_rests_on_is_refused(
    github: FakeGitHubActions, verifier: BuilderTokenVerifier, claim: str
) -> None:
    with pytest.raises(AuthenticationError) as refused:
        await verifier.verify(github.token(**dict[str, Any]({claim: None})), "fetch")
    assert refused.value.category == "missing_claim"


@pytest.mark.asyncio
async def test_a_tokens_times_hold_with_the_services_leeway(
    github: FakeGitHubActions, verifier: BuilderTokenVerifier
) -> None:
    now = int(time.time())
    late = github.token(exp=now - JWT_LEEWAY_SECONDS // 2)
    assert (await verifier.verify(late, "fetch")).run_id == "13801234567"  # expired within the leeway: still taken
    cases: list[tuple[dict[str, Any], str]] = [
        ({"exp": now - JWT_LEEWAY_SECONDS - 30}, "token_expired"),
        ({"iat": now + 3600}, "invalid_token"),  # issued in the future
        ({"nbf": now + 3600}, "invalid_token"),  # not valid yet
    ]
    for claims, category in cases:
        with pytest.raises(AuthenticationError) as refused:
            await verifier.verify(github.token(**claims), "fetch")
        assert refused.value.category == category, claims


@pytest.mark.asyncio
async def test_only_githubs_own_keys_sign(github: FakeGitHubActions, verifier: BuilderTokenVerifier) -> None:
    forger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AuthenticationError) as same_kid:
        await verifier.verify(github.token(signing_key=forger), "fetch")
    assert same_kid.value.category == "invalid_signature"
    with pytest.raises(AuthenticationError) as unknown:
        await verifier.verify(github.token(kid="key-2", signing_key=forger), "fetch")
    assert unknown.value.category == "unknown_kid"
    no_kid = jwt.encode({"iss": GITHUB_ACTIONS_ISSUER}, github.keys["key-1"], algorithm="RS256")
    with pytest.raises(AuthenticationError) as unnamed:
        await verifier.verify(no_kid, "fetch")
    assert unnamed.value.category == "missing_kid"
    symmetric = jwt.encode(
        {"iss": GITHUB_ACTIONS_ISSUER}, "a shared secret, at least thirty-two bytes long", algorithm="HS256"
    )
    with pytest.raises(AuthenticationError) as hmac:
        await verifier.verify(symmetric, "fetch")
    assert hmac.value.category == "unsupported_algorithm"


WHOLE: dict[str, Any] = {
    "builder_repository": "biosimulations/compose-builder",
    "builder_repository_id": "874512",
    "builder_repository_owner_id": "54331",
    "builder_workflow_shas": f"{APPROVED}, {OTHER_COMMIT}",
    "builder_audience": "https://compose.example.org/",
}


def test_the_settings_name_one_whole_builder_repository_or_none() -> None:
    assert BuilderRepository.of(Settings()) is None  # the default: no builder versions
    repository = BuilderRepository.of(Settings(**WHOLE))
    assert repository is not None
    assert repository.workflow_ref == WORKFLOW_REF
    assert repository.approved_workflow_shas == {APPROVED, OTHER_COMMIT}
    assert repository.audience_of("report") == "https://compose.example.org/builder/report"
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
    [*((name, value) for name, value in WHOLE.items() if name != "builder_repository"), ("builder_workflow", "b.yml")],
)
def test_builder_settings_without_the_repository_fail_at_startup(name: str, value: str) -> None:
    """Rather than leave builder versions off without a word when it is the repository's name that is missing."""
    with pytest.raises(ValidationError, match=f"{name.upper()} given without BUILDER_REPOSITORY"):
        Settings(**dict[str, Any]({name: value}))


@pytest.mark.asyncio
async def test_the_service_keeps_one_verifier_per_configured_repository_until_closed() -> None:
    """`get_builder_verifier` reads the settings at use: none without a builder repository, else one verifier per
    repository, so its keys are fetched once for every request; `aclose_builder_verifiers` closes and drops each."""
    assert get_builder_verifier() is None  # the default settings: no builder versions
    try:
        with override_settings(**WHOLE):
            verifier = get_builder_verifier()
            assert verifier is not None and verifier.repository == BuilderRepository.of(get_settings())
            assert get_builder_verifier() is verifier
        with override_settings(**{**WHOLE, "builder_audience": "https://other.example.org/"}):
            other = get_builder_verifier()
            assert other is not None and other is not verifier
            assert other.repository.audience_of("fetch") == "https://other.example.org/builder/fetch"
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
