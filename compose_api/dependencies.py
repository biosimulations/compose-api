import logging
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from compose_api.authentication import aclose_verifiers
from compose_api.common.gateway.models import Namespace
from compose_api.common.hpc.slurm_service import SlurmService
from compose_api.common.ssh.ssh_service import get_ssh_service
from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService, DatabaseServiceSQL
from compose_api.db.db_utils import create_db
from compose_api.db.deployment import ensure_deployment_id
from compose_api.environments.builder_tokens import aclose_builder_verifiers
from compose_api.log_config import setup_logging
from compose_api.observability.ingest import EventIngester
from compose_api.simulation.data_service import DataService, DataServiceHpc
from compose_api.simulation.hpc_utils import get_internal_experiment_dir
from compose_api.simulation.job_monitor import JobMonitor
from tests.fixtures.mocks import TestDataService

if TYPE_CHECKING:
    from compose_api.simulation.submission_worker import SubmissionWorker

logger = logging.getLogger(__name__)
setup_logging(logger)


# ------- postgres database service (standalone or pytest) ------

global_postgres_engine: AsyncEngine | None = None


def set_postgres_engine(engine: AsyncEngine | None) -> None:
    global global_postgres_engine
    global_postgres_engine = engine


def get_postgres_engine() -> AsyncEngine | None:
    global global_postgres_engine
    return global_postgres_engine


# ------- this deployment's identity (#543), read from its database at startup ------

global_deployment_id: str | None = None


def set_deployment_id(deployment_id: str | None) -> None:
    global global_deployment_id
    global_deployment_id = deployment_id


def get_deployment_id() -> str | None:
    return global_deployment_id


# ------- simulation database service (standalone or pytest) ------

global_database_service: DatabaseService | None = None


def set_database_service(database_service: DatabaseService | None) -> None:
    global global_database_service
    global_database_service = database_service


def get_database_service() -> DatabaseService | None:
    global global_database_service
    return global_database_service


def get_required_database_service() -> DatabaseService:
    global global_database_service
    if global_database_service is None:
        raise ValueError("Database service is not initialized")
    return global_database_service


# ------- simulation service (standalone or pytest) ------

from compose_api.simulation.simulation_service import SimulationService, SimulationServiceHpc  # noqa: E402

global_simulation_service: SimulationService | None = None


def set_simulation_service(simulation_service: SimulationService | None) -> None:
    global global_simulation_service
    global_simulation_service = simulation_service


def get_simulation_service() -> SimulationService | None:
    global global_simulation_service
    return global_simulation_service


def get_required_simulation_service() -> SimulationService:
    global global_simulation_service
    if global_simulation_service is None:
        raise ValueError("Simulation service is not initialized")
    return global_simulation_service


# ------ job monitor (standalone) -----------------------------

global_job_monitor: JobMonitor | None = None


def set_job_monitor(job_monitor: JobMonitor | None) -> None:
    global global_job_monitor
    global_job_monitor = job_monitor


def get_job_monitor() -> JobMonitor | None:
    global global_job_monitor
    return global_job_monitor


def get_required_job_monitor() -> JobMonitor:
    global global_job_monitor
    if global_job_monitor is None:
        raise ValueError("Job monitor is not initialized")
    return global_job_monitor


# ------ data service (standalone or pytest) ------------------

global_data_service: DataService | None = None


def set_data_service(data_service: DataService | None) -> None:
    global global_data_service
    global_data_service = data_service


def get_data_service() -> DataService | None:
    global global_data_service
    return global_data_service


# ------ initialized standalone application (standalone) ------


# Server-side TCP keepalives for the API's sessions: Postgres probes an idle client after 60 s and drops it
# after 6 unanswered probes 10 s apart. A session's advisory locks (SimulatorDatabaseService.container_lock)
# end with it, so a pod lost with its node (no FIN or RST) frees them in about 2 minutes, not the OS
# default of about 2 hours.
SESSION_KEEPALIVES = {"tcp_keepalives_idle": "60", "tcp_keepalives_interval": "10", "tcp_keepalives_count": "6"}


def get_async_engine(url: str, enable_ssl: bool = True, **engine_params: Any) -> AsyncEngine:
    connect_args: dict[str, Any] = {"server_settings": dict(SESSION_KEEPALIVES)}
    if not enable_ssl:
        connect_args["ssl"] = "disable"
    engine_params["connect_args"] = {**connect_args, **engine_params.get("connect_args", {})}
    return create_async_engine(url, **engine_params)


# -- the submission worker (docs/plan-durable-submission.md): takes queued runs to SLURM -- #

global_submission_worker: "SubmissionWorker | None" = None


def set_submission_worker(worker: "SubmissionWorker | None") -> None:
    global global_submission_worker
    global_submission_worker = worker


def get_submission_worker() -> "SubmissionWorker | None":
    return global_submission_worker


async def init_standalone(enable_ssl: bool = True) -> None:
    _settings = get_settings()

    # set services that don't require params (currently using hpc)
    set_simulation_service(SimulationServiceHpc())
    if _settings.namespace == Namespace.DEVELOPMENT or _settings.namespace == Namespace.TEST:
        set_data_service(TestDataService())
    else:
        set_data_service(DataServiceHpc())

    PG_USER = _settings.postgres_user
    PG_PSWD = _settings.postgres_password
    PG_DATABASE = _settings.postgres_database
    PG_HOST = _settings.postgres_host
    PG_PORT = _settings.postgres_port
    PG_POOL_SIZE = _settings.postgres_pool_size
    PG_MAX_OVERFLOW = _settings.postgres_max_overflow
    PG_POOL_TIMEOUT = _settings.postgres_pool_timeout
    PG_POOL_RECYCLE = _settings.postgres_pool_recycle
    if not PG_USER or not PG_PSWD or not PG_DATABASE or not PG_HOST or not PG_PORT:
        raise ValueError("Postgres connection settings are not properly configured.")
    postgres_url = f"postgresql+asyncpg://{PG_USER}:{PG_PSWD}@{PG_HOST}:{PG_PORT}/{PG_DATABASE}"
    engine = get_async_engine(
        url=postgres_url,
        enable_ssl=enable_ssl,
        echo=True,
        pool_size=PG_POOL_SIZE,
        max_overflow=PG_MAX_OVERFLOW,
        pool_timeout=PG_POOL_TIMEOUT,
        pool_recycle=PG_POOL_RECYCLE,
    )
    set_postgres_engine(engine)

    logging.warning("calling create_db() to create missing tables and apply pending migrations")
    await create_db(engine)
    set_deployment_id(await ensure_deployment_id(engine))

    database = DatabaseServiceSQL(engine)
    set_database_service(database)

    slurm_service = SlurmService(ssh_service=get_ssh_service())

    namespace = Namespace(_settings.namespace)
    event_ingester = EventIngester(
        database_service=database,
        experiment_dir=lambda experiment_id: get_internal_experiment_dir(experiment_id, namespace),
    )
    job_monitor = JobMonitor(
        database_service=database,
        slurm_service=slurm_service,
        event_ingester=event_ingester,
    )
    if _settings.build_backend == "k8s":
        from compose_api.simulation.build_k8s import K8sPoller

        job_monitor.register_backend("k8s", K8sPoller())  # container builds as Kubernetes Jobs
    set_job_monitor(job_monitor)

    from compose_api.simulation.submission_worker import SubmissionWorker  # late: it imports the simulation modules

    set_submission_worker(SubmissionWorker(database, get_required_simulation_service(), job_monitor))


async def shutdown_standalone() -> None:
    mongodb_service = get_database_service()
    if mongodb_service:
        await mongodb_service.close()

    engine = get_postgres_engine()
    if engine:
        await engine.dispose()

    set_simulation_service(None)
    set_database_service(None)
    set_deployment_id(None)
    set_data_service(None)

    worker = get_submission_worker()
    if worker:
        await worker.close()
        set_submission_worker(None)

    job_monitor = get_job_monitor()
    if job_monitor:
        await job_monitor.close()
        set_job_monitor(None)

    await aclose_verifiers()
    await aclose_builder_verifiers()


def verify_service(service: DatabaseService | DataService | SimulationService | None) -> None:
    if service is None:
        logger.error(f"{service.__module__} is not initialized")
        raise HTTPException(status_code=500, detail=f"{service.__module__} is not initialized")
