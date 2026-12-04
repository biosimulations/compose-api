import logging

from fastapi import APIRouter, Depends

from compose_api.authentication import (
    OptionalPrincipal,
    get_optional_principal,
)
from compose_api.authorization import OptionalCaller, roles_of
from compose_api.common.gateway.models import RouterConfig, ServerMode
from compose_api.dependencies import (
    get_database_service,
    get_required_database_service,
)
from compose_api.registry.access import simulators_hidden_from
from compose_api.simulation.handlers import (
    get_simulator_versions,
)
from compose_api.simulation.models import (
    BiGraphComputeType,
    BiGraphProcess,
    BiGraphStep,
    RegisteredSimulators,
)

logger = logging.getLogger(__name__)

# Deprecated (docs/plan-sedml.md, "Concepts"): these lists read Postgres tables nothing writes any more. The catalog is
# GET /registry/entries; what an environment provides is GET /registry/environments/{name}/manifest.


def get_server_url(dev: bool = True) -> ServerMode:
    return ServerMode.DEV if dev else ServerMode.PROD


# -- app components -- #

config = RouterConfig(router=APIRouter(), prefix="/core", dependencies=[Depends(get_optional_principal)])


@config.router.get(
    path="/simulator/list",
    response_model=RegisteredSimulators,
    operation_id="get-simulator-list",
    deprecated=True,
    tags=["Compute"],
    dependencies=[Depends(get_database_service)],
    summary="Get the list of simulators",
)
async def get_simulator_list(caller: OptionalCaller) -> RegisteredSimulators:
    registered = await get_simulator_versions()
    hidden = await simulators_hidden_from(get_database_service(), roles_of(caller), caller)  # private, or not theirs
    return RegisteredSimulators(versions=[v for v in registered.versions if v.database_id not in hidden])


@config.router.get(
    path="/processes/list",
    response_model=list[BiGraphProcess],
    operation_id="get-processes-list",
    deprecated=True,
    tags=["Compute"],
    dependencies=[Depends(get_database_service)],
    summary="Get the list of processes",
)
async def get_processes_list(principal: OptionalPrincipal) -> list[BiGraphProcess]:
    computes = await get_required_database_service().get_package_db().list_all_computes(BiGraphComputeType.PROCESS)
    return [c for c in computes if isinstance(c, BiGraphProcess)]


@config.router.get(
    path="/steps/list",
    response_model=list[BiGraphStep],
    operation_id="get-steps-list",
    deprecated=True,
    tags=["Compute"],
    dependencies=[Depends(get_database_service)],
    summary="Get the list of processes",
)
async def get_steps_list(principal: OptionalPrincipal) -> list[BiGraphStep]:
    computes = await get_required_database_service().get_package_db().list_all_computes(BiGraphComputeType.STEP)
    return [c for c in computes if isinstance(c, BiGraphStep)]


# @config.router.post(
#     path="/simulator/register/bspil",
#     response_model=list[RegisteredPackage],
#     operation_id="regsiter-bspil",
#     tags=["Simulators"],
#     dependencies=[Depends(get_database_service)],
#     summary="Register the package that contains Copasi and Tellurium.",
# )
# async def register_bspil() -> list[RegisteredPackage]:
#     with open(os.path.dirname(__file__) + "/copasi.jinja") as f:
#         dependencies, _ = determine_dependencies(f.read(), whitelist_entries=allow_list)
#         dependencies = await get_required_database_service().get_package_db(
#         ).dependencies_not_in_database(dependencies)
#     package_outlines = introspect_package(dependencies)
#     registered_packages = []
#     for p in package_outlines:
#         registered_packages.append(await get_required_database_service().get_package_db().insert_package(p))
#     return registered_packages


# @config.router.get(
#     path="/simulator/process/list",
#     response_model=RegisteredSimulators,
#     operation_id="get-processes-list",
#     tags=["Simulators"],
#     dependencies=[Depends(get_database_service)],
#     summary="Get the list of processes.",
# )
# async def get_process_list() -> RegisteredProcesses:
#     pass


# @config.router.get(
#     path="/simulator/versions",
#     response_model=RegisteredSimulators,
#     operation_id="get-simulator-versions",
#     tags=["Simulators"],
#     dependencies=[Depends(get_database_service), Depends(get_postgres_engine)],
#     summary="get the list of available simulator versions",
# )
# async def get_simulator_versions() -> RegisteredSimulators:
#     sim_db_service = get_database_service()
#     if sim_db_service is None:
#         logger.error("Simulation database service is not initialized")
#         raise HTTPException(status_code=500, detail="Simulation database service is not initialized")
#     try:
#         simulators = await sim_db_service.list_simulators()
#         return RegisteredSimulators(versions=simulators)
#     except Exception as e:
#         logger.exception("Error getting list of simulation versions")
#         raise HTTPException(status_code=500, detail=str(e)) from e
