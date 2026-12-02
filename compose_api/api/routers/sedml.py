"""SED-ML archives run as process-bigraph documents on several solvers (docs/plan-sedml.md, phase 3).

`/sedml/preview` translates an archive and says what each solver would run; `/sedml/run` submits one run per task and
accepted solver, each carrying the original archive (the `sedml-omex` dataset), grouped by a comparison
(`/comparisons`)."""

import logging
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, UploadFile

from compose_api.api.errors import SEDML_REFUSED, NoTaskAccepted, Rejection
from compose_api.authentication import OptionalPrincipal, describe_caller, get_optional_principal
from compose_api.authorization import Caller, RequestedVisibility, ownership_at_submit
from compose_api.common.gateway.models import RouterConfig
from compose_api.dependencies import get_required_database_service
from compose_api.environments.versions import VersionUnavailableError, resolve_versions
from compose_api.registry.solvers import Solver
from compose_api.registry.validation import SubmissionRejectedError
from compose_api.sedml import service
from compose_api.sedml.models import SedmlPreview, SedmlRunResult, SedmlTask, Tolerances
from compose_api.sedml.translator import Translation, TranslatorUnavailableError
from compose_api.simulation.labels import LabelError, clean_description, clean_tags
from compose_api.simulation.models import Ownership

logger = logging.getLogger(__name__)

config = RouterConfig(router=APIRouter(), prefix="/sedml", dependencies=[Depends(get_optional_principal)])


MAX_ARCHIVE = 100 * 1024 * 1024
Solvers = Annotated[list[str] | None, Query(description="Solvers to run (registry/solvers.yaml); all when omitted")]
EnvironmentVersionRefs = Annotated[
    list[str] | None,
    Query(
        description="Environment versions to run in: environment@number (registry_env@2) or environment@default,"
        " repeatable; an environment not named runs at its default"
    ),
]


async def _saved(upload: UploadFile) -> Path:
    """The upload as a temporary file; 400 unless it is a COMBINE/OMEX archive."""
    tmp = Path(tempfile.mkdtemp(prefix="sedml-upload-")) / Path(upload.filename or "source.omex").name
    with tmp.open("wb") as f:
        shutil.copyfileobj(upload.file, f, length=1024 * 1024)
    if tmp.stat().st_size == 0 or tmp.stat().st_size > MAX_ARCHIVE:
        raise HTTPException(status_code=400, detail="the archive is empty or larger than 100 MB")
    if not zipfile.is_zipfile(tmp):
        raise HTTPException(
            status_code=400, detail="expected a COMBINE/OMEX archive (a zip) holding SED-ML and its models"
        )
    return tmp


async def _translate(source: Path, solver_ids: list[str] | None) -> tuple[Translation, list[Solver]]:
    try:
        solvers = service.chosen_solvers(solver_ids)
        return await service.translate_upload(source, solvers), solvers
    except service.SolverUnknownError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except TranslatorUnavailableError as e:
        logger.exception("SED-ML translation is not available")
        raise HTTPException(status_code=503, detail="SED-ML translation is not available on this deployment") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _tasks(translation: Translation, solvers: list[Solver]) -> list[SedmlTask]:
    return [
        SedmlTask(
            sedml=t.sedml,
            task=t.task,
            name=t.name,
            template=t.template,
            solvers=list(t.archives),
            refused=[s.id for s in solvers if s.id not in t.archives],
            reports=list(t.reports),
        )
        for t in translation.tasks
    ]


@config.router.post(
    path="/preview",
    response_model=SedmlPreview,
    operation_id="preview-sedml",
    tags=["SED-ML"],
    summary="Translate a SED-ML archive without running it: its tasks, and what each solver would run or why not",
)
async def preview_sedml(archive: UploadFile, principal: OptionalPrincipal, solvers: Solvers = None) -> SedmlPreview:
    source = await _saved(archive)
    translation, chosen = await _translate(source, solvers)
    return SedmlPreview(source=translation.source, tasks=_tasks(translation, chosen), findings=translation.findings)


@config.router.post(
    path="/run",
    response_model=SedmlRunResult,
    operation_id="run-sedml",
    tags=["SED-ML"],
    summary="Run each task of a SED-ML archive on several solvers, one run per solver, grouped by a comparison",
    responses={400: SEDML_REFUSED},
)
async def run_sedml(
    background_tasks: BackgroundTasks,
    archive: UploadFile,
    principal: OptionalPrincipal,
    solvers: Solvers = None,
    task: Annotated[list[str] | None, Query(description="Only these SED-ML task ids; all when omitted")] = None,
    tags: Annotated[list[str] | None, Query(description="Tags for every run")] = None,
    description: str | None = None,
    rel_tol: Annotated[float, Query(gt=0)] = Tolerances().rel_tol,
    abs_tol_min: Annotated[float, Query(ge=0)] = Tolerances().abs_tol_min,
    abs_tol_scale: Annotated[float, Query(ge=0)] = Tolerances().abs_tol_scale,
    environment_version: EnvironmentVersionRefs = None,
    visibility: RequestedVisibility = None,
) -> SedmlRunResult:
    logger.info("SED-ML submission from %s", describe_caller(principal))
    ownership = ownership_at_submit(principal, visibility)
    source = await _saved(archive)
    tolerances = Tolerances(rel_tol=rel_tol, abs_tol_min=abs_tol_min, abs_tol_scale=abs_tol_scale)
    return await run_archive(
        source, None, solvers, task, tags, description, tolerances, background_tasks,
        environment_versions=environment_version, ownership=ownership, caller=principal,
    )  # fmt: skip


async def run_archive(
    source: Path,
    source_label: str | None,
    solver_ids: list[str] | None,
    tasks: list[str] | None,
    tags: list[str] | None,
    description: str | None,
    tolerances: Tolerances,
    background_tasks: BackgroundTasks,
    references: dict[str, dict[str, dict[str, list[float]]]] | None = None,
    environment_versions: list[str] | None = None,
    ownership: Ownership | None = None,
    *,
    caller: Caller | None,
) -> SedmlRunResult:
    """Translate, submit one run per accepted task and solver, and answer with the comparisons (`/sedml/run`, and the
    source shortcuts in sources.py). `source_label` defaults to `upload:<file name>`. `environment_versions` names
    versions of the solvers' environments (docs/plan-environment-versions.md, step 5); the rest run at their default."""
    try:
        run_tags, run_description = clean_tags(tags), clean_description(description)
    except LabelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    translation, chosen = await _translate(source, solver_ids)
    try:
        versions = await resolve_versions(
            get_required_database_service(),
            environment_versions,
            {s.environment for s in chosen},
            require_all=False,
            caller=caller,
        )
    except (VersionUnavailableError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        ids = await service.submit(
            translation, source, source_label or f"upload:{translation.source}", chosen, tasks, run_tags,
            run_description, tolerances, background_tasks, references=references, environment_versions=versions,
            ownership=ownership,
        )  # fmt: skip
    except SubmissionRejectedError as e:
        raise HTTPException(
            status_code=400, detail=Rejection(message=e.message, violations=e.violations).model_dump()
        ) from e
    if not ids:
        raise HTTPException(
            status_code=400,
            detail=NoTaskAccepted(
                message="no task was accepted by any solver", findings=translation.findings
            ).model_dump(),
        )
    db = get_required_database_service()
    comparisons = []
    for comparison_id in ids:
        row = await db.get_comparisons_db().get(comparison_id)
        if row is not None:
            comparisons.append(await service.comparison_view(row))
    return SedmlRunResult(comparisons=comparisons, findings=translation.findings)
