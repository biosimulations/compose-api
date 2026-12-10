"""What viva-mcp shows a caller of this API's registry: the catalog, environments, processes, steps and simulators.

The expected answer is never written here: it is this API's own answer to the same request, read directly from the
app. viva-mcp passes these through, so any field it drops, renames or reformats is a failure.
"""

import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

import httpx
import pytest
import pytest_asyncio

from compose_api.db.database_service import DatabaseService
from compose_api.simulation.models import BiGraphComputeOutline, BiGraphComputeType, PackageOutline, PackageType
from tests.fixtures.postgres_fixtures import register_prebuilt
from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp
from tests.registry.test_environments import PDE_IMAGE, PDE_MANIFEST

pytestmark = [needs_viva_mcp, pytest.mark.asyncio]

Start = Callable[..., Awaitable[VivaMcp]]

# viva-mcp tool -> (the key its answer is under, the route it reads)
REGISTRY_TOOLS = {
    "catalog": ("catalog", "/registry/entries"),
    "list_environments": ("environments", "/registry/environments"),
    "list_processes": ("processes", "/core/processes/list"),
    "list_steps": ("steps", "/core/steps/list"),
    "list_simulators": ("simulators", "/core/simulator/list"),
}


#: Fields this API sets at the moment it answers, so two requests never agree on them.
ANSWER_TIME = {"/core/simulator/list": "timestamp"}


@pytest_asyncio.fixture
async def registry(database_service: DatabaseService) -> AsyncGenerator[None]:
    """An environment with a read-back manifest, and a package with one process and one step, removed afterwards."""
    version = await register_prebuilt(database_service, "viva-pde-particle", PDE_IMAGE)
    await database_service.get_environments_db().set_contents(version.database_id, None, PDE_MANIFEST)
    packages = database_service.get_package_db()
    package = await packages.insert_package(
        PackageOutline(
            package_type=PackageType.PYPI,
            name=f"viva-mcp-catalog-{uuid.uuid4().hex[:8]}",
            compute=[
                BiGraphComputeOutline(
                    module="viva_mcp_catalog.processes",
                    name="Grow",
                    compute_type=BiGraphComputeType.PROCESS,
                    inputs='{"mass": "float"}',
                    outputs='{"mass": "float"}',
                ),
                BiGraphComputeOutline(
                    module="viva_mcp_catalog.steps",
                    name="Divide",
                    compute_type=BiGraphComputeType.STEP,
                    inputs='{"mass": "float"}',
                    outputs='{"cells": "integer"}',
                ),
            ],
        )
    )
    try:
        yield
    finally:
        for compute in [*package.processes, *package.steps]:
            await packages.delete_bigraph_compute(compute)
        await packages.delete_bigraph_package(package)


@pytest.mark.usefixtures("registry")
@pytest.mark.parametrize("tool", sorted(REGISTRY_TOOLS))
async def test_a_registry_tool_passes_this_apis_answer_through_unchanged(
    tool: str, viva_mcp: Start, http_api_client: httpx.AsyncClient
) -> None:
    """Falsifies: viva-mcp reads a registry route this version no longer serves, or alters what it answers."""
    key, route = REGISTRY_TOOLS[tool]

    server = await viva_mcp()
    async with server.client() as c:
        shown: Any = (await c.call_tool(tool, {})).structured_content
    direct = await http_api_client.get(route)
    assert direct.status_code == 200

    expected = direct.json()
    if route in ANSWER_TIME:
        shown[key].pop(ANSWER_TIME[route])
        expected.pop(ANSWER_TIME[route])
    assert shown[key] == expected
    assert shown[key], f"{route} answered nothing to compare"  # an empty answer would prove nothing
