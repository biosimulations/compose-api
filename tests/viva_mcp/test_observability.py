"""A run's record, events, trace and datasets through viva-mcp, for the caller who may read them.

The run is ``ingested`` (tests/fixtures/dataset_fixtures.py): private to alice, with events and datasets
registered by the real ingester from its event files. The expected answer is this API's own, to the same token.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.api.test_authorization import ALICE
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.dataset_fixtures import CSV
from tests.fixtures.viva_mcp_fixtures import PUBLIC_URL, VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio, pytest.mark.usefixtures("authenticated_identity_client")]

Start = Callable[..., Awaitable[VivaMcp]]


async def _call(server: VivaMcp, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
    async with server.client(token) as c:
        data: dict[str, Any] = (await c.call_tool(tool, arguments)).structured_content or {}
        return data


#: viva-mcp tool -> (the key its answer is under, the route it reads, that route's parameters beyond the run's id)
RUN_TOOLS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "simulation_detail": ("detail", "/simulations/{id}", {}),
    "simulation_events": ("events", "/results/simulation/events", {"limit": 200}),
    "simulation_trace": ("trace", "/results/simulation/trace", {}),
    "list_datasets": ("datasets", "/datasets", {"available": "true", "limit": 100, "offset": 0}),
}


@pytest.mark.parametrize("tool", sorted(RUN_TOOLS))
async def test_a_run_tool_passes_this_apis_answer_to_its_owner_through_unchanged(
    tool: str,
    viva_mcp: Start,
    fake_auth0: FakeAuth0,
    http_api_client: httpx.AsyncClient,
    ingested: tuple[int, Path],
) -> None:
    """Falsifies: viva-mcp reads a route this version no longer serves, alters its answer, or loses the caller's
    token on the way, so a private run's owner sees nothing."""
    simulation_id, _ = ingested
    token = fake_auth0.token(sub=ALICE.subject)
    key, route, params = RUN_TOOLS[tool]

    shown = await _call(await viva_mcp(), token, tool, simulation_id=simulation_id)
    in_path = "{id}" in route
    direct = await http_api_client.get(
        route.format(id=simulation_id),
        params=params if in_path else {"simulation_id": simulation_id, **params},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert direct.status_code == 200, direct.text
    assert shown[key] == direct.json() and shown[key], f"{route} answered nothing to compare"


@pytest.mark.parametrize("mine", [False, True])
async def test_list_simulations_passes_this_apis_answer_through_unchanged(
    mine: bool,
    viva_mcp: Start,
    fake_auth0: FakeAuth0,
    http_api_client: httpx.AsyncClient,
    ingested: tuple[int, Path],
) -> None:
    """Falsifies: viva-mcp's filters (``limit``, ``mine``) no longer reach this API's ``/simulations`` as it reads
    them, or the page is altered on the way; checked by alice, whose private run must be on her page."""
    simulation_id, _ = ingested
    token = fake_auth0.token(sub=ALICE.subject)
    shown = await _call(await viva_mcp(), token, "list_simulations", mine=mine)
    params: dict[str, Any] = {"limit": 20, "offset": 0} | ({"mine": "true"} if mine else {})
    direct = await http_api_client.get("/simulations", params=params, headers={"Authorization": f"Bearer {token}"})
    assert direct.status_code == 200, direct.text
    assert shown["simulations"] == direct.json()
    assert simulation_id in {s["simulation_id"] for s in shown["simulations"]["simulations"]}


async def test_fetch_dataset_returns_a_small_dataset_inline_with_its_public_link(
    viva_mcp: Start,
    fake_auth0: FakeAuth0,
    http_api_client: httpx.AsyncClient,
    ingested: tuple[int, Path],
) -> None:
    """Falsifies: viva-mcp can't read this API's dataset record or content, or links a route it doesn't serve."""
    simulation_id, _ = ingested
    token = fake_auth0.token(sub=ALICE.subject)
    server = await viva_mcp()
    listed = await _call(server, token, "list_datasets", simulation_id=simulation_id)
    (csv_dataset,) = [d for d in listed["datasets"]["datasets"] if d["path"] == "output/a.csv"]

    shown = await _call(server, token, "fetch_dataset", dataset_id=csv_dataset["id"])
    assert shown["content"] == CSV.decode() and shown["bytes"] == len(CSV)
    assert shown["download_url"].startswith(PUBLIC_URL)
    linked = await http_api_client.get(
        shown["download_url"].removeprefix(PUBLIC_URL), headers={"Authorization": f"Bearer {token}"}
    )
    assert linked.status_code == 200 and linked.content == CSV, "the link names a route this API doesn't serve"
