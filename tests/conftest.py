import pytest
import pytest_asyncio  # noqa: F401

from tests.fixtures.api_fixtures import (  # noqa: F401
    fastapi_app,
    http_api_client,
    in_memory_api_client,
    local_base_url,
)
from tests.fixtures.auth_fixtures import auth0_verifier, authenticated_identity_client, fake_auth0  # noqa: F401
from tests.fixtures.builder_fixtures import (  # noqa: F401
    builder_github,
    builder_repository,
    builder_verifier,
    github_actions,
    pulls,
    read,
    role_builder_repository,
)
from tests.fixtures.cli_fixtures import (  # noqa: F401
    cli_config_path,
    cli_subprocess_env,
    fake_compose_api,
    fake_tenant,
    no_network_or_browser,
    no_os_keyring,
    windows_credential_manager,
)
from tests.fixtures.dataset_fixtures import ingested  # noqa: F401
from tests.fixtures.mash_up_fixtures import builds, locks  # noqa: F401
from tests.fixtures.mongodb_fixtures import (  # noqa: F401
    mongo_test_client,
    mongo_test_collection,
    mongo_test_database,
    mongodb_container,
)
from tests.fixtures.postgres_fixtures import async_postgres_engine, database_service, postgres_url  # noqa: F401
from tests.fixtures.private_source_fixtures import fake_github  # noqa: F401
from tests.fixtures.simulation_fixtures import (  # noqa: F401
    PRODUCTION_SIMULATOR_DEF_HASH,
    job_monitor,
    production_simulator_def,
    simulation_service_slurm,
    simulator,
)
from tests.fixtures.slurm_fixtures import (  # noqa: F401
    data_service,
    simulation_request,
    slurm_service,
    slurm_template_hello_1s,
    slurm_template_hello_10s,
    slurm_template_hello_TEMPLATE,
    ssh_service,
)
from tests.fixtures.slurm_fixtures_backend import (  # noqa: F401
    SlurmBackend,
    _container_cluster,
    cluster_credentials_present,
    docker_available,
    selected_slurm_backend,
    slurm_backend,
)
from tests.fixtures.sources_fixtures import recorded_sources, submitted  # noqa: F401
from tests.fixtures.viva_mcp_fixtures import compose_api_server, viva_mcp, viva_mcp_on_production  # noqa: F401


def pytest_addoption(parser: "pytest.Parser") -> None:
    parser.addoption(
        "--slurm-backend",
        action="append",
        default=[],
        choices=["container", "cluster"],
        help=(
            "Which SLURM backend(s) to run the scheduler tests against. Repeatable. "
            "Defaults to 'container' when Docker is available, otherwise nothing. "
            "Use 'cluster' for the real submit host (needs a key and VPN)."
        ),
    )


def pytest_generate_tests(metafunc: "pytest.Metafunc") -> None:
    """Parameterise any test that asks for a `slurm_backend` over the selected backends.

    One test body, one parameter, so the two backends cannot drift. A test left with no
    backend is skipped with a reason that says what to do, never silently passed.
    """
    if "selected_slurm_backend" not in metafunc.fixturenames:
        return
    chosen: list[str] = list(metafunc.config.getoption("--slurm-backend"))
    if not chosen:
        chosen = ["container"] if docker_available() else []

    if any(mark.name == "cluster_only" for mark in metafunc.definition.iter_markers()):
        # The container has no simulator images and cannot run a --fakeroot singularity
        # build, so these need the real submit host and only run when it is asked for.
        chosen = [kind for kind in chosen if kind == "cluster"]
        reason = "needs the real SLURM cluster: rerun with --slurm-backend cluster"
    else:
        reason = "no SLURM backend selected: start Docker, or pass --slurm-backend"

    params: list[object] = list(chosen) or [pytest.param(None, marks=pytest.mark.skip(reason=reason), id="unavailable")]
    metafunc.parametrize("selected_slurm_backend", params, indirect=True, scope="session")
