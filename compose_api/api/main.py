import asyncio
import importlib
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.cors import CORSMiddleware

from compose_api.api.routers import builder as builder_routes
from compose_api.api.webapp import mount_webapp
from compose_api.authentication import BEARER_SCHEME_NAME
from compose_api.common.gateway.models import ServerMode
from compose_api.config import get_settings
from compose_api.dependencies import (
    get_deployment_id,
    get_job_monitor,
    get_required_database_service,
    get_submission_worker,
    init_standalone,
    shutdown_standalone,
)
from compose_api.environments import lifecycle
from compose_api.environments.versions import NoDefaultVersionError
from compose_api.simulation import images
from compose_api.version import __version__

logger = logging.getLogger(__name__)


APP_VERSION = __version__
APP_TITLE = "compose-api"
APP_ORIGINS = [
    "http://0.0.0.0:8000",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8888",
    "http://127.0.0.1:4200",
    "http://127.0.0.1:4201",
    "http://127.0.0.1:4202",
    "http://localhost:4200",
    "http://localhost:4201",
    "http://localhost:4202",
    "http://localhost:8888",
    "http://localhost:8000",
    "http://localhost:3001",
    "https://compose.cam.uchc.edu",
]

# APP_SERVERS: list[dict[str, str]] = [
#     {"url": ServerMode.PROD, "description": "Production server"},
#     {"url": ServerMode.DEV, "description": "Main Development server"},
#     {"url": ServerMode.PORT_FORWARD_DEV, "description": "Local port-forward"},
# ]
APP_SERVERS = None
APP_ROUTERS = [
    "curated",
    "simulation",
    "simulations",
    "results",
    "compute",
    "datasets",
    "registry",
    "sedml",
    "comparisons",
    "sources",
    "suites",
    "auth",
    "favorites",
]  # for now, just referencing core
assets_dir = Path(get_settings().assets_dir)
ACTIVE_URL = ServerMode.detect(assets_dir / "dev" / "config" / ".dev_env")


# -- app configuration: lifespan and middleware -- #


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    # configure and start standalone services (data, sim, db, etc)
    dev_mode = os.getenv("DEV_MODE", "0")
    start_standalone = partial(init_standalone)
    if bool(int(dev_mode)):
        logger.warning("Development Mode is currently engaged!!!", stacklevel=1)
        start_standalone.keywords["enable_ssl"] = True
    await start_standalone()

    # --- JobMonitor setup ---
    job_monitor = get_job_monitor()
    if not job_monitor:
        raise RuntimeError("JobMonitor is not initialized. Please check your configuration.")
    await job_monitor.start_polling(interval_seconds=5)  # configurable interval
    worker = get_submission_worker()
    if worker is not None:
        worker.start()  # resumes whatever a previous process left queued or in hand

    # the backfill and verification of simulators' images (docs/plan-environment-builds.md, phase 2)
    verifying = asyncio.create_task(
        images.verify_images_periodically(
            get_required_database_service().get_simulator_db(), get_settings().image_verify_interval_seconds
        )
    )

    # builder versions whose run never reports fail, and those a restart left building are pulled again
    # (docs/plan-builder-versions.md, step 2)
    watching = asyncio.create_task(
        lifecycle.watch_builder_versions_periodically(
            get_required_database_service(), get_settings().builder_watch_interval_seconds
        )
    )

    try:
        yield
    finally:
        verifying.cancel()
        watching.cancel()
        # the watch, then the pulls it resumed, end before the services they use are closed
        await asyncio.gather(watching, return_exceptions=True)
        await lifecycle.stop_resumed_pulls()
        await job_monitor.close()
    await shutdown_standalone()


app = FastAPI(title=APP_TITLE, version=APP_VERSION, servers=APP_SERVERS, lifespan=lifespan)


@app.exception_handler(NoDefaultVersionError)
async def _no_default_version(_request: Request, error: NoDefaultVersionError) -> JSONResponse:
    """A run that needs a default version on a deployment that has none yet (D8.1): unavailable until an
    administrator makes one, whichever route started the run."""
    return JSONResponse(status_code=503, content={"detail": str(error)})


app.add_middleware(
    CORSMiddleware, allow_origins=APP_ORIGINS, allow_credentials=True, allow_methods=["*"], allow_headers=["*"]
)
for api_name in APP_ROUTERS:
    try:
        api = importlib.import_module(f"compose_api.api.routers.{api_name}")
        app.include_router(
            api.config.router,
            prefix=api.config.prefix,
            dependencies=api.config.dependencies,
        )
    except Exception:
        logger.exception(f"Could not register the following api: {api_name}")
# Only the builder workflow's trusted jobs call these, with GitHub's OIDC tokens, never a person's: so outside the
# business routers, each of which takes the caller's Auth0 identity, and outside the published API its clients and CLI
# cover.
app.include_router(builder_routes.config.router, prefix=builder_routes.config.prefix, include_in_schema=False)


def _openapi_with_optional_bearer() -> dict[str, Any]:
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = FastAPI.openapi(app)  # builds and caches app.openapi_schema; amended in place below
    schema.setdefault("components", {}).setdefault("securitySchemes", {})[BEARER_SCHEME_NAME] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "JWT",
        "description": "Optional Auth0 access token for this API. Omit it to call anonymously.",
    }
    # Default is document-level: openapi-python-client 0.29 types any operation carrying a
    # `security` entry as requiring AuthenticatedClient, even when that entry allows anonymous ({}).
    schema["security"] = [{}, {BEARER_SCHEME_NAME: []}]
    return schema


app.openapi = _openapi_with_optional_bearer  # type: ignore[method-assign]
mount_webapp(app, Path(get_settings().webapp_dist_dir))


# -- app-level endpoints -- #


@app.get("/health", tags=["BIOSIM API"])
async def check_health() -> dict[str, str]:
    health = {"docs": f"{ACTIVE_URL}{app.docs_url}", "version": APP_VERSION}
    # Stable for this deployment, distinct between deployments, opaque (#543). Absent until startup has read it from
    # the database, and absent means unsupported to a client, so it is left out rather than sent as null.
    deployment_id = get_deployment_id()
    if deployment_id is not None:
        health["deployment_id"] = deployment_id
    return health


@app.get("/version", tags=["BIOSIM API"])
async def get_version() -> str:
    return APP_VERSION


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, loop="auto")  # noqa: S104 binding to all interfaces
    logger.info("API Gateway Server started")
