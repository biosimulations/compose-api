"""The builder workflow's trusted jobs (docs/plan-builder-versions.md, B5): each request is authenticated by the job's
GitHub Actions OIDC token, addressed to its endpoint, never by a person's token. A service with no builder repository
(`BUILDER_REPOSITORY` empty) takes no builder versions: these routes answer 404. Registered on the app outside the
published API (compose_api/api/main.py), as the web app's own routes are."""

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, ValidationError

from compose_api.api.errors import error
from compose_api.authentication import AuthenticationError, _parse_bearer_token, _unauthorized
from compose_api.common.gateway.models import RouterConfig
from compose_api.db.database_service import DatabaseService
from compose_api.db.services.environments_db import IMAGE_HELD_FAILURE, ReportOutcome
from compose_api.dependencies import get_required_database_service
from compose_api.environments import builder, lifecycle
from compose_api.environments.builder import BuilderBundle
from compose_api.environments.builder_tokens import BuilderVerifiers, Endpoint, RunWord, get_builder_verifier
from compose_api.environments.source_credentials import SourceCredentialsError
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState

logger = logging.getLogger(__name__)

config = RouterConfig(router=APIRouter(), prefix="/builder", dependencies=[])


async def _verified(request: Request, verifier: BuilderVerifiers, endpoint: Endpoint) -> RunWord:
    token = _parse_bearer_token(request)
    if token is None:
        raise AuthenticationError("missing_credentials")
    return await verifier.verify(token, endpoint)


def _trusted_job(endpoint: Endpoint) -> Callable[..., Awaitable[RunWord]]:
    """The run whose trusted job sent the request, by its token for ``endpoint``: 404 when this service takes no
    builder versions, 401 for any other token (its category is logged, not answered)."""

    async def word(
        request: Request, verifier: Annotated[BuilderVerifiers | None, Depends(get_builder_verifier)]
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
    response_model_exclude_none=True,
    responses={
        401: error("Not a token of a trusted job of the approved builder workflow, addressed to this endpoint"),
        404: error("No builder versions here, or no version awaits this run (another run, a re-run, or one reported)"),
        409: error("The run was already given its version's private sources: once only"),
        503: error("The version's private sources cannot be read now"),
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
    bundle = builder.bundle_of(version)
    try:
        private = await builder.private_sources_of(get_required_database_service(), version)
    except builder.SourcesFetchedError:
        logger.warning("Run %s asked again for %s's private sources: given nothing", word.run_id, version.label)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="its private sources were already given to this run"
        ) from None
    except SourceCredentialsError as e:
        logger.warning("Run %s is given no token for %s's private sources: %s", word.run_id, version.label, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="its private sources cannot be read now"
        ) from None
    return bundle.model_copy(update={"private": private})


class BuilderReceipt(BaseModel):
    """A run's report, taken: its version, now pulling its image."""

    version: str = Field(description="The version the run built, as `environment@number`")
    state: VersionState


async def _capped_body(request: Request, limit: int) -> bytes | None:
    """The request's body, or None when it is longer than ``limit``, read no further than that."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


def _what_is_wrong(e: ValidationError) -> str:
    """Where a report departs from its form, by the report's own fields, and how, each said once: never a value or a
    name it sent (an extra field's, a key's), which are a run's claims, kept as its version's failure."""

    def where(loc: tuple[int | str, ...]) -> str:
        if not loc:
            return "body"
        return str(loc[0]) if loc[0] in builder.BuilderReport.model_fields else "a field it does not have"

    return "; ".join(dict.fromkeys(f"{where(d['loc'])}: {d['msg']}" for d in e.errors(include_input=False)))


class _Refused(Exception):
    """A report refused: the status it is answered with, and why, as its version's failure says it."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


async def _taken(
    database_service: DatabaseService, version: EnvironmentVersion, word: RunWord, request: Request
) -> tuple[ReportOutcome, EnvironmentVersion | None, SimulatorVersion]:
    """The report in the request's body, taken for ``version`` (`builder.take_report`); `_Refused` for one larger than
    `builder.MAX_REPORT_BYTES` (read no further), one that is not a builder report, or a read-back that cannot be
    judged."""
    body = await _capped_body(request, builder.MAX_REPORT_BYTES)
    if body is None:
        raise _Refused(status.HTTP_413_CONTENT_TOO_LARGE, f"its report is larger than {builder.MAX_REPORT_BYTES} bytes")
    try:
        report = builder.BuilderReport.model_validate_json(body)
    except ValidationError as e:
        why = f"its report is not a builder report: {_what_is_wrong(e)}"
        raise _Refused(status.HTTP_422_UNPROCESSABLE_CONTENT, why) from None
    try:
        return await builder.take_report(database_service, version, word, report)
    except builder.ReportError as e:
        raise _Refused(status.HTTP_422_UNPROCESSABLE_CONTENT, f"its run's read-back cannot be taken: {e}") from None


@config.router.post(
    "/report",
    operation_id="report-builder-build",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BuilderReceipt,
    responses={
        401: error("Not a token of a trusted job of the approved builder workflow, addressed to this endpoint"),
        404: error("No builder versions here, or no version awaits this run (another run, a re-run, or one reported)"),
        409: error("The image is already a version of the version's environment: the version failed"),
        413: error(f"Larger than {builder.MAX_REPORT_BYTES} bytes: the version failed"),
        422: error("Not a builder report, or a read-back that cannot be judged: the version failed"),
    },
    summary="The image a builder workflow run built for its version, by digest, and what the build read back from it",
)
async def report_builder_build(
    word: Annotated[RunWord, Depends(_trusted_job("report"))],
    request: Request,
    background_tasks: BackgroundTasks,
) -> BuilderReceipt:
    """Taken once per run: the first report of the run its version awaits makes the version `building`, and its image
    is pulled (`lifecycle.pull_builder_version`), never built here (B4a). The body is read only once the token is
    verified, and no further than `builder.MAX_REPORT_BYTES`; a report that cannot be taken fails the version, saying
    why."""
    database_service = get_required_database_service()
    version = await builder.awaiting(database_service, word)
    if version is None:
        logger.info("No builder version awaits run %s (attempt %s)", word.run_id, word.run_attempt)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no builder version awaits this run")
    try:
        outcome, stood, simulator = await _taken(database_service, version, word, request)
    except _Refused as refused:
        failed = await database_service.get_environments_db().fail_builder_run(
            version.database_id, word.run_id, refused.detail
        )
        logger.warning(
            "Refused run %s's report for %s (failed: %s): %s", word.run_id, version.label, failed, refused.detail
        )
        raise HTTPException(status_code=refused.status_code, detail=refused.detail) from None
    if outcome == ReportOutcome.NOT_AWAITED or stood is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no builder version awaits this run")
    if outcome == ReportOutcome.IMAGE_HELD:
        logger.warning("Run %s built an image another version of %s holds", word.run_id, version.environment)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=IMAGE_HELD_FAILURE)
    logger.info("Run %s built %s: %s", word.run_id, stood.label, stood.image)
    background_tasks.add_task(lifecycle.pull_builder_version, stood, simulator)
    return BuilderReceipt(version=stood.label, state=stood.state)


@config.router.post(
    "/failure",
    operation_id="report-builder-failure",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BuilderReceipt,
    responses={
        401: error("Not a token of a trusted job of the approved builder workflow, addressed to this endpoint"),
        404: error("No builder versions here, or no version awaits this run (another run, a re-run, or one reported)"),
    },
    summary="A builder workflow run failed: the version it was building fails",
)
async def report_builder_failure(word: Annotated[RunWord, Depends(_trusted_job("failure"))]) -> BuilderReceipt:
    """The word of the run's trusted failure job (`if: failure()`) that the run failed: the version that awaits it
    fails, naming the run's page (`builder.failed_run`), in one step that takes no version whose report was taken.
    Nothing the run sends is read: the token says which run it is, and that is all a failure says."""
    database_service = get_required_database_service()
    version = await builder.awaiting(database_service, word)
    if version is None or not await database_service.get_environments_db().fail_builder_run(
        version.database_id, word.run_id, builder.failed_run(version)
    ):
        logger.info("No builder version awaits failed run %s (attempt %s)", word.run_id, word.run_attempt)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no builder version awaits this run")
    logger.warning("Run %s failed: %s failed", word.run_id, version.label)
    return BuilderReceipt(version=version.label, state=VersionState.FAILED)
