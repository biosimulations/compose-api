"""A builder run's word (docs/plan-builder-versions.md, B5): the GitHub Actions OIDC token of one of the builder
repository's trusted jobs, fetch or publish.

The build job, which runs the builder's code, holds no token (its workflow gives it no `id-token` permission), so a
token is proof that the request came from a trusted job of a run of the builder workflow, as it is at a commit an
administrator approved, on main, started by a dispatch: GitHub signs which repository (by id), which workflow file at
which ref and commit, which event and which run. One audience per endpoint, so a token taken for fetching cannot be used
to report. Which run the service dispatched is checked where the run's version is (the run's id and attempt are given
back here); GitHub's claims are strings (docs.github.com, actions/concepts/security/openid-connect, its example token).
"""

from dataclasses import dataclass
from typing import Any, Literal

import httpx
import jwt

from compose_api.authentication import ALLOWED_ALGORITHMS, JWT_LEEWAY_SECONDS, AuthenticationError, JwksCache
from compose_api.config import Settings, get_settings

GITHUB_ACTIONS_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_ACTIONS_JWKS = f"{GITHUB_ACTIONS_ISSUER}/.well-known/jwks"
MAIN = "refs/heads/main"
DISPATCH = "workflow_dispatch"
Endpoint = Literal["fetch", "report", "failure"]
#: what every token must carry, besides the registered claims
_CLAIMS = (
    "repository_id",
    "repository_owner_id",
    "workflow_ref",
    "workflow_sha",
    "event_name",
    "run_id",
    "run_attempt",
)


@dataclass(frozen=True)
class BuilderRepository:
    """The builder repository whose workflow's trusted jobs the service believes (`builder_*` settings)."""

    name: str  # owner/name
    repository_id: str
    owner_id: str
    workflow: str  # its path in the repository
    approved_workflow_shas: frozenset[str]
    audience: str  # this service's URL; each endpoint's audience is it plus /builder/<endpoint>

    @property
    def workflow_ref(self) -> str:
        """The workflow file at main, as GitHub names it in `workflow_ref`."""
        return f"{self.name}/{self.workflow}@{MAIN}"

    def audience_of(self, endpoint: Endpoint) -> str:
        return f"{self.audience.rstrip('/')}/builder/{endpoint}"

    @classmethod
    def of(cls, settings: Settings) -> "BuilderRepository | None":
        """The configured builder repository; None when there is none (no builder versions)."""
        if not settings.builder_repository:
            return None
        return cls(
            name=settings.builder_repository,
            repository_id=settings.builder_repository_id,
            owner_id=settings.builder_repository_owner_id,
            workflow=settings.builder_workflow,
            approved_workflow_shas=frozenset(s.strip() for s in settings.builder_workflow_shas.split(",")),
            audience=settings.builder_audience,
        )


@dataclass(frozen=True)
class RunWord:
    """Which run of the builder workflow a verified token came from: the builder repository's run."""

    repository: BuilderRepository
    run_id: str
    run_attempt: str
    workflow_sha: str


class BuilderTokenVerifier:
    """Verifies the builder repository's trusted jobs' tokens against GitHub's signing keys."""

    def __init__(
        self,
        repository: BuilderRepository,
        jwks: JwksCache | None = None,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.repository = repository
        self._jwks = jwks or JwksCache(GITHUB_ACTIONS_JWKS, client=client)

    async def aclose(self) -> None:
        await self._jwks.aclose()

    async def verify(self, token: str, endpoint: Endpoint) -> RunWord:
        """The run a token for ``endpoint`` came from; `AuthenticationError` (its category safe to log) for any token
        that is not a trusted job's of the approved builder workflow, dispatched, at main."""
        claims = await self._signed_claims(token, endpoint)
        if not all(isinstance(claims[name], str) and claims[name] for name in _CLAIMS):
            raise AuthenticationError("malformed_claim")
        repository = self.repository
        if claims["repository_id"] != repository.repository_id or claims["repository_owner_id"] != repository.owner_id:
            raise AuthenticationError("other_repository")
        if claims["workflow_ref"] != repository.workflow_ref:
            raise AuthenticationError("other_workflow")  # another file, or the workflow at another ref
        if claims["workflow_sha"] not in repository.approved_workflow_shas:
            raise AuthenticationError("unapproved_workflow")
        if claims["event_name"] != DISPATCH:
            raise AuthenticationError("not_dispatched")
        # A job of a reusable workflow the approved one calls carries the caller's claims, the ones checked above;
        # only job_workflow_ref and job_workflow_sha name the workflow its steps come from (docs.github.com,
        # oidc-with-reusable-workflows). Whatever GitHub gives an ordinary job, absent or the same, it is this one.
        if (
            claims.get("job_workflow_ref", claims["workflow_ref"]) != claims["workflow_ref"]
            or claims.get("job_workflow_sha", claims["workflow_sha"]) != claims["workflow_sha"]
        ):
            raise AuthenticationError("reusable_workflow")
        return RunWord(repository, claims["run_id"], claims["run_attempt"], claims["workflow_sha"])

    async def _signed_claims(self, token: str, endpoint: Endpoint) -> dict[str, Any]:
        """The token's claims, once GitHub's key, the issuer, the endpoint's audience and the times check out, with
        every claim `verify` reads present."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AuthenticationError("malformed_token") from None
        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise AuthenticationError("unsupported_algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AuthenticationError("missing_kid")
        key = await self._jwks.get_key(kid)
        try:
            return jwt.decode(
                token,
                key=key,
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=self.repository.audience_of(endpoint),
                issuer=GITHUB_ACTIONS_ISSUER,
                # strict_aud: one audience, this endpoint's, never a list that holds it among others
                options={"require": ["exp", "iat", "iss", "aud", *_CLAIMS], "strict_aud": True},
                leeway=JWT_LEEWAY_SECONDS,
            )
        except jwt.ExpiredSignatureError:
            raise AuthenticationError("token_expired") from None
        except jwt.InvalidAudienceError:
            raise AuthenticationError("invalid_audience") from None
        except jwt.InvalidIssuerError:
            raise AuthenticationError("invalid_issuer") from None
        except jwt.InvalidSignatureError:
            raise AuthenticationError("invalid_signature") from None
        except jwt.MissingRequiredClaimError:
            raise AuthenticationError("missing_claim") from None
        except jwt.PyJWTError:
            raise AuthenticationError("invalid_token") from None


_verifiers: dict[BuilderRepository, BuilderTokenVerifier] = {}


def get_builder_verifier() -> BuilderTokenVerifier | None:
    """The verifier for the configured builder repository, or None when there is none (no builder versions). One per
    repository, resolved at use, so `override_settings` takes effect as it does for the Auth0 verifier."""
    repository = BuilderRepository.of(get_settings())
    if repository is None:
        return None
    verifier = _verifiers.get(repository)
    if verifier is None:
        verifier = _verifiers[repository] = BuilderTokenVerifier(repository)
    return verifier


async def aclose_builder_verifiers() -> None:
    """Close the HTTP client behind each builder verifier this process made, then drop them (at shutdown)."""
    verifiers = list(_verifiers.values())
    _verifiers.clear()
    for verifier in verifiers:
        await verifier.aclose()
