"""Find simulations: list them, newest first, and describe one with what its run recorded.

Every simulation the caller may read (docs/plan-observability.md O7, O8), with its latest SLURM job. A simulation's id
is what ``POST /simulation/run`` returned as ``simulation_database_id``, and what every other route takes.
"""

import datetime
from collections.abc import Mapping, Set
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from compose_api.api.errors import error
from compose_api.api.routers.favorites import starred_refs
from compose_api.authentication import get_optional_principal
from compose_api.authorization import (
    Caller,
    OptionalCaller,
    can_cancel,
    can_change_visibility,
    can_read,
    readable_clause,
    roles_of,
)
from compose_api.common.gateway.models import RouterConfig
from compose_api.db.services.datasets_db import DatasetQuery
from compose_api.db.services.environments_db import VersionLink
from compose_api.db.services.simulators_db import SUBMITTING, SimulationQuery, SimulationRow
from compose_api.dependencies import get_database_service, get_required_database_service, get_simulation_service
from compose_api.environments.versions import may_see, prebuilt_images, prebuilt_names
from compose_api.favorites import FavoriteKind
from compose_api.registry.access import hidden_environments
from compose_api.simulation import handlers
from compose_api.simulation.hpc_utils import get_singularity_hash
from compose_api.simulation.labels import LABEL_KEYS, LabelError, parse_label_filters
from compose_api.simulation.models import (
    SimulationCancellation,
    SimulationDetail,
    SimulationPage,
    SimulationSummary,
    SubmissionInfo,
    SubmissionState,
    VersionRef,
    Visibility,
    VisibilityChange,
    VisibilityChanged,
)
from compose_api.simulation.prebuilt import prebuilt_definition, prebuilt_image_of

config = RouterConfig(router=APIRouter(), prefix="/simulations", dependencies=[Depends(get_optional_principal)])

StatusFilter = Literal[
    "submitting",
    "waiting",
    "queued",
    "pending",
    "running",
    "completed",
    "failed",
    "cancelled",
    "out_of_memory",
    "suspended",
    "timeout",
    "unknown",
]


def _iso(value: datetime.datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo else value.replace(tzinfo=datetime.UTC)
    return aware.astimezone(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _simulator_label(container_def: str, names: Mapping[str, str]) -> str | None:
    """The prebuilt environment's name if one of its versions has the image (``names``: image to name), else the
    image; None for a built container."""
    from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr

    image = prebuilt_image_of(
        ContainerizationFileRepr(representation=container_def, containerization_engine=ContainerizationEngine.APPTAINER)
    )
    if image is None:
        return None
    return names.get(image, image)


def _summary(
    row: SimulationRow,
    names: Mapping[str, str],
    versions: Mapping[int, VersionRef],
    caller: Caller | None,
    favorites: Set[str] = frozenset(),
) -> SimulationSummary:
    run = row.run
    owner = row.simulation.owner_sub
    version_id = row.simulation.environment_version_id
    return SimulationSummary(
        simulation_id=row.simulation.id,
        created_at=_iso(row.simulation.created_at),
        experiment_id=row.simulation.experiment_id,
        simulator_id=row.simulator.id,
        simulator=_simulator_label(row.simulator.container_def, names),
        container_def_hash=row.simulator.container_def_hash,
        visibility=Visibility(row.simulation.visibility),
        mine=caller is not None and owner is not None and owner == caller.subject,
        favorite=str(row.simulation.id) in favorites,
        status=run.status.to_job_status().value if run is not None else SUBMITTING,
        slurm_job_id=run.slurmjobid if run is not None else None,
        start_time=str(run.start_time) if run is not None and run.start_time else None,
        end_time=str(run.end_time) if run is not None and run.end_time else None,
        exit_code=run.exit_code if run is not None else None,
        error_message=run.error_message if run is not None else None,
        trace_id=run.trace_id if run is not None else None,
        labels=dict(row.simulation.labels or {}),
        tags=list(row.simulation.tags or []),
        description=row.simulation.description,
        submission=_submission(row),
        environment_version=versions.get(version_id) if version_id is not None else None,
    )


def _submission(row: SimulationRow) -> SubmissionInfo | None:
    queued = row.submission
    if queued is None:
        return None
    return SubmissionInfo(
        state=SubmissionState(queued.state),
        queue=queued.queue,
        position=row.position,
        attempts=queued.attempts,
        last_error=queued.last_error,
    )


async def _version_refs() -> dict[int, VersionRef]:
    """Every version by its id, named by its environment's current name."""
    return {link.version_id: link.ref for link in await _version_links()}


async def _version_links() -> list[VersionLink]:
    return await get_required_database_service().get_environments_db().version_links()


def _versions_matching(
    links: list[VersionLink], environment: str | None, environment_version: str | None
) -> list[int] | None:
    """The ids of the versions the filters name (None: no filter); a name or version that does not exist is a 400."""
    if environment is None and environment_version is None:
        return None
    matching = links
    if environment is not None:
        matching = [link for link in matching if link.ref.environment == environment]
        if not matching:
            raise HTTPException(status_code=400, detail=f"No environment named {environment!r} has versions")
    if environment_version is not None:
        name, _, number = environment_version.rpartition("@")
        if not name or not number.isdigit():
            detail = f"{environment_version!r}: use name@number, e.g. registry_env@5"
            raise HTTPException(status_code=400, detail=detail)
        matching = [link for link in matching if link.ref == VersionRef(environment=name, number=int(number))]
        if not matching:
            raise HTTPException(status_code=400, detail=f"No environment version {environment_version}")
    return [link.version_id for link in matching]


def _container_hash(simulator: str, images: Mapping[str, str]) -> str:
    """A prebuilt environment's name as its default image's definition hash (``images``: name to image); anything
    else is taken as a hash prefix."""
    image = images.get(simulator)
    return get_singularity_hash(prebuilt_definition(image)) if image is not None else simulator


@config.router.get(
    path="",
    response_model=SimulationPage,
    operation_id="list-simulations",
    responses={401: error("`mine` or `favorite` without a signed-in caller")},
    tags=["Simulations"],
    summary="List simulations, newest first, each with its latest SLURM job",
)
async def list_simulations(
    caller: OptionalCaller,
    status: Annotated[StatusFilter | None, Query(description="Only simulations in this state")] = None,
    simulator: Annotated[
        str | None,
        Query(description="Only this prebuilt simulator (by name), or container definitions with this hash prefix"),
    ] = None,
    simulator_id: Annotated[int | None, Query(description="Only simulations that used this simulator")] = None,
    environment: Annotated[
        str | None, Query(description="Only simulations that ran in a version of this environment")
    ] = None,
    environment_version: Annotated[
        str | None, Query(description="Only simulations that ran in this environment version, as name@number")
    ] = None,
    since: Annotated[
        datetime.datetime | None, Query(description="Only simulations created at or after this time")
    ] = None,
    label: Annotated[
        list[str] | None,
        Query(
            description="Only simulations with this label, as key:value; repeatable, all must match. "
            f"Keys: {', '.join(LABEL_KEYS)}"
        ),
    ] = None,
    tag: Annotated[
        list[str] | None, Query(description="Only simulations with this tag; repeatable, all must match")
    ] = None,
    mine: Annotated[
        bool, Query(description="Only those the caller submitted, signed in; needs a signed-in caller")
    ] = False,
    favorite: Annotated[
        bool,
        Query(description="Only those the caller starred (`PUT /favorites/simulation/{id}`); needs a signed-in caller"),
    ] = False,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SimulationPage:
    try:
        labels = parse_label_filters(label)
    except LabelError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if (mine or favorite) and caller is None:
        raise HTTPException(
            status_code=401,
            detail="Listing your own or your favorite simulations needs a signed-in caller",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # a private repository's environment is unknown to a caller without its role (registry/access.py), and another
    # caller's user version to anyone but its creator (environments/versions.py)
    hidden = await hidden_environments(get_database_service(), roles_of(caller))
    links = [
        link
        for link in await _version_links()
        if link.ref.environment not in hidden and may_see(link.restricted_to, caller)
    ]
    query = SimulationQuery(
        status=status,
        container_def_hash=_container_hash(simulator, await prebuilt_images(get_database_service()))
        if simulator
        else None,
        simulator_id=simulator_id,
        environment_version_ids=_versions_matching(links, environment, environment_version),
        since=since if since is None or since.tzinfo else since.replace(tzinfo=datetime.UTC),
        labels=labels,
        tags=[t.strip() for t in tag or [] if t.strip()],
        owner_sub=caller.subject if mine and caller is not None else None,
        favorite_of=caller.subject if favorite and caller is not None else None,
        limit=limit,
        offset=offset,
    )
    rows, total = (
        await get_required_database_service().get_simulator_db().page_simulations(query, readable_clause(caller))
    )
    following = offset + len(rows)
    names = await prebuilt_names(get_database_service())
    versions = {link.version_id: link.ref for link in links}
    favorites = await starred_refs(caller, FavoriteKind.SIMULATION)
    return SimulationPage(
        simulations=[_summary(r, names, versions, caller, favorites) for r in rows],
        total=total,
        next_offset=following if following < total else None,
    )


@config.router.get(
    path="/{simulation_id}",
    response_model=SimulationDetail,
    operation_id="get-simulation",
    responses={404: error("The simulation does not exist, or the caller may not read it")},
    tags=["Simulations"],
    summary="Describe one simulation: its latest SLURM job, and how many events and datasets its run recorded",
)
async def get_simulation(simulation_id: int, caller: OptionalCaller) -> SimulationDetail:
    db = get_required_database_service()
    row = await db.get_simulator_db().get_simulation_row(simulation_id)
    if row is None or not can_read(caller, row.simulation.to_simulation_access()):
        raise HTTPException(status_code=404, detail=f"Simulation with id {simulation_id} not found.")
    summary = _summary(
        row,
        await prebuilt_names(db),
        await _version_refs(),
        caller,
        await starred_refs(caller, FavoriteKind.SIMULATION),
    )
    event_count = await db.get_events_db().count_events(summary.trace_id) if summary.trace_id else 0
    _, dataset_count = await db.get_datasets_db().page(
        DatasetQuery(simulation_id=simulation_id, available=None, limit=1)
    )
    return SimulationDetail(**summary.model_dump(), event_count=event_count, dataset_count=dataset_count)


@config.router.patch(
    path="/{simulation_id}",
    response_model=VisibilityChanged,
    operation_id="change-simulation-visibility",
    responses={
        401: error("Changing a run's visibility needs a signed-in caller"),
        403: error("The caller is neither the run's owner nor an admin, or the run has no owner"),
        404: error("The simulation does not exist, or the caller may not read it"),
        409: error("The run is compared with runs the caller may not change"),
    },
    tags=["Simulations"],
    summary="Make a run public or private; the other runs of every comparison it is in change with it",
)
async def change_simulation_visibility(
    simulation_id: int, change: VisibilityChange, caller: OptionalCaller
) -> VisibilityChanged:
    """By its owner or a configured admin (docs/plan-favorites-and-studies.md, step 1b). A comparison is readable only
    when all its runs are, so a SED-ML run's runs change together; a run with no owner stays public."""
    if caller is None:
        raise HTTPException(
            status_code=401,
            detail="Changing a simulation's visibility needs a signed-in caller",
            headers={"WWW-Authenticate": "Bearer"},
        )
    db = get_required_database_service()
    found = await db.get_simulator_db().get_simulations_access([simulation_id])
    if not found or not can_read(caller, found[0]):
        raise HTTPException(status_code=404, detail=f"Simulation with id {simulation_id} not found.")
    if not can_change_visibility(caller, found[0]):
        detail = (
            "A run with no owner stays public"
            if found[0].owner_sub is None
            else "Only its owner may change this simulation's visibility"
        )
        raise HTTPException(status_code=403, detail=detail)
    ids = await db.get_comparisons_db().fellow_members(simulation_id) or [simulation_id]
    others = [
        a for a in await db.get_simulator_db().get_simulations_access(ids) if not can_change_visibility(caller, a)
    ]
    if others:
        listed = ", ".join(str(a.simulation_id) for a in others)
        raise HTTPException(
            status_code=409, detail=f"Simulation {simulation_id} is compared with runs you may not change: {listed}"
        )
    await db.get_simulator_db().set_visibility(ids, change.visibility)
    return VisibilityChanged(visibility=change.visibility, simulation_ids=ids)


@config.router.delete(
    path="/{simulation_id}",
    response_model=SimulationCancellation,
    status_code=202,
    operation_id="cancel-simulation",
    responses={
        401: error("Cancelling needs a signed-in caller"),
        403: error("The simulation has an owner, and the caller is neither it nor an admin"),
        404: error("The simulation does not exist, or the caller may not read it"),
        409: error("The run has finished, or is being submitted to SLURM right now"),
        502: error("SLURM could not be asked to cancel the job; try again"),
    },
    tags=["Simulations"],
    summary="Cancel a run: withdraw it from the queue, or ask SLURM to cancel its job",
)
async def cancel_simulation(simulation_id: int, caller: OptionalCaller) -> SimulationCancellation:
    """A run with an owner may be cancelled by its owner or a configured admin; one without (anonymous, from before
    owners were stamped, or started by the service), by any signed-in caller who may read it
    (docs/plan-favorites-and-studies.md, F4)."""
    if caller is None:
        raise HTTPException(
            status_code=401,
            detail="Cancelling a simulation needs a signed-in caller",
            headers={"WWW-Authenticate": "Bearer"},
        )
    db = get_required_database_service()
    row = await db.get_simulator_db().get_simulation_row(simulation_id)
    if row is None or not can_read(caller, row.simulation.to_simulation_access()):
        raise HTTPException(status_code=404, detail=f"Simulation with id {simulation_id} not found.")
    if not can_cancel(caller, row.simulation.to_simulation_access()):
        raise HTTPException(status_code=403, detail="Only its owner may cancel this simulation")
    try:
        return await handlers.cancel_simulation(
            simulation_id,
            requested_by=caller.subject,
            database_service=db,
            simulation_service_slurm=get_simulation_service(),
        )
    except handlers.CancelRefusedError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except handlers.CancelUnavailableError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
