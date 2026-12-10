"""Published models through viva-mcp: searching BioModels and BioSimulations, and running an entry on every solver.

Upstream is answered from recorded responses (``recorded_sources``) and runs are recorded instead of submitted
(``submitted``), exactly as the SED-ML route tests do, so nothing here reaches the network or a cluster. Running an
entry translates its SED-ML, so those tests need the translator (``make pblang``).
"""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError

from tests.fixtures.sources_fixtures import PROJECT, needs_translator
from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio, pytest.mark.usefixtures("recorded_sources")]

Start = Callable[..., Awaitable[VivaMcp]]


async def _call(server: VivaMcp, tool: str, **arguments: Any) -> dict[str, Any]:
    async with server.client() as c:
        data: dict[str, Any] = (await c.call_tool(tool, arguments)).structured_content or {}
        return data


@pytest.mark.parametrize(
    ("tool", "arguments", "key", "route", "params"),
    [
        (
            "search_biomodels",
            {"query": "repressilator"},
            "models",
            "/sources/biomodels/search",
            {"q": "repressilator", "limit": 20, "curated": "true"},
        ),
        (
            "search_biosimulations",
            {"query": ""},
            "projects",
            "/sources/biosimulations/projects",
            {"q": "", "limit": 20},
        ),
    ],
)
async def test_a_search_passes_this_apis_answer_through_unchanged(
    viva_mcp: Start,
    http_api_client: httpx.AsyncClient,
    recorded_sources: list[str],
    tool: str,
    arguments: dict[str, Any],
    key: str,
    route: str,
    params: dict[str, str],
) -> None:
    """Falsifies: viva-mcp searches a route or with parameters this version doesn't serve, or alters the hits."""
    shown = await _call(await viva_mcp(), tool, **arguments)
    asked_by_viva_mcp = list(recorded_sources)
    direct = await http_api_client.get(route, params=params)
    assert direct.status_code == 200, direct.text
    assert shown[key] == direct.json() and shown[key], f"{route} answered nothing to compare"
    assert asked_by_viva_mcp, "viva-mcp's search never reached upstream through the recorded answers"


async def test_a_search_this_api_refuses_as_unprocessable_reaches_the_caller_with_its_reason(viva_mcp: Start) -> None:
    """Falsifies: a 422 reaches the caller without the field it names, read from the ``loc`` of each error in this
    API's 422 body (FastAPI's list of field errors). The client names the field, not FastAPI's message."""
    async with (await viva_mcp()).client() as c:
        with pytest.raises(ToolError, match=r"invalid \(query\.q\) \(HTTP 422 from GET /sources/biomodels/search\)"):
            await c.call_tool("search_biomodels", {"query": ""})


@needs_translator
async def test_a_project_run_returns_every_solvers_database_id(viva_mcp: Start, submitted: dict[str, Any]) -> None:
    """Falsifies: the ids viva-mcp hands back are not the runs' database ids (the ``simulation_database_id`` bug),
    or it drops a solver's run."""
    shown = await _call(await viva_mcp(), "run_biosimulations_project", project_id=PROJECT)
    recorded_ids = [sim_id for _request, sim_id, _experiment in submitted["runs"]]
    assert len(recorded_ids) == 3 and sorted(shown["simulation_ids"]) == sorted(recorded_ids)


@needs_translator
async def test_a_biomodels_run_returns_its_runs_database_ids(viva_mcp: Start, submitted: dict[str, Any]) -> None:
    """Falsifies: as above, for a BioModels entry."""
    shown = await _call(await viva_mcp(), "run_biomodel", model_id="BIOMD0000000012")
    recorded_ids = [sim_id for _request, sim_id, _experiment in submitted["runs"]]
    assert recorded_ids and sorted(shown["simulation_ids"]) == sorted(recorded_ids)


@needs_translator
@pytest.mark.parametrize(("burst", "refused"), [(3, True), (4, False)])
async def test_every_run_of_a_multi_solver_call_is_charged_to_the_run_budget(
    viva_mcp: Start, submitted: dict[str, Any], burst: int, refused: bool
) -> None:
    """Falsifies: a call that starts three runs is charged as one, so the hourly budget under-counts real compute.

    With a budget of 3 (and no refill to speak of), a three-solver project run spends it all and the next run call
    is refused; with 4, one run is left for it."""
    server = await viva_mcp(VIVA_MCP_RUN_BURST=str(burst), VIVA_MCP_RUNS_PER_HOUR="0.001")
    async with server.client() as c:
        first = (await c.call_tool("run_biosimulations_project", {"project_id": PROJECT})).structured_content or {}
        assert len(first["simulation_ids"]) == 3
        if refused:
            with pytest.raises(MCPError, match="simulation budget is used up"):
                await c.call_tool("run_biomodel", {"model_id": "BIOMD0000000012"})
        else:
            await c.call_tool("run_biomodel", {"model_id": "BIOMD0000000012"})
