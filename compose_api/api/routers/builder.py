"""The builder workflow's trusted jobs (docs/plan-builder-versions.md, B5): each request is authenticated by the job's
GitHub Actions OIDC token, addressed to its endpoint, never by a person's token. A service with no builder repository
(`BUILDER_REPOSITORY` empty) takes no builder versions: these routes answer 404. Registered on the app outside the
published API (compose_api/api/main.py), as the web app's own routes are."""

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from compose_api.api.errors import error
from compose_api.authentication import AuthenticationError, _parse_bearer_token, _unauthorized
from compose_api.common.gateway.models import RouterConfig
from compose_api.dependencies import get_required_database_service
from compose_api.environments import builder
from compose_api.environments.builder import BuilderBundle
from compose_api.environments.builder_tokens import BuilderTokenVerifier, Endpoint, RunWord, get_builder_verifier

logger = logging.getLogger(__name__)

config = RouterConfig(router=APIRouter(), prefix="/builder", dependencies=[])


async def _verified(request: Request, verifier: BuilderTokenVerifier, endpoint: Endpoint) -> RunWord:
    token = _parse_bearer_token(request)
    if token is None:
        raise AuthenticationError("missing_credentials")
    return await verifier.verify(token, endpoint)


def _trusted_job(endpoint: Endpoint) -> Callable[..., Awaitable[RunWord]]:
    """The run whose trusted job sent the request, by its token for ``endpoint``: 404 when this service takes no
    builder versions, 401 for any other token (its category is logged, not answered)."""

    async def word(
        request: Request, verifier: Annotated[BuilderTokenVerifier | None, Depends(get_builder_verifier)]
    ) -> RunWord:
        if verifier is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="this service takes no builder versions")
        try:
            return await _verified(request, verifier, endpoint)
        except AuthenticationError as e:
            logger.info("Rejected a builder job's token at %s: %s", endpoint, e.category)
            raise _unauthorized() from None

    return word


@config.router.get(
    "/fetch",
    operation_id="fetch-builder-bundle",
    response_model=BuilderBundle,
    responses={
        401: error("Not a token of a trusted job of the approved builder workflow, addressed to this endpoint"),
        404: error("No builder versions here, or no version awaits this run (another run, a re-run, or one reported)"),
    },
    summary="The build files of the version a builder workflow run was dispatched for",
)
async def fetch_builder_bundle(
    word: Annotated[RunWord, Depends(_trusted_job("fetch"))], response: Response
) -> BuilderBundle:
    response.headers["Cache-Control"] = "no-store"
    version = await builder.awaiting(get_required_database_service(), word)
    if version is None:
        logger.info("No builder version awaits run %s (attempt %s)", word.run_id, word.run_attempt)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no builder version awaits this run")
    return builder.bundle_of(version)
