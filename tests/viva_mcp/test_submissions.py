"""Uploading a composite through viva-mcp's ``run_simulation``: what this API refuses reaches the caller with its
reasons, and what it accepts comes back as the run's database id, which status and cancel then act on.

The refusals happen before this API consults any service, so they need no cluster. An accepted run is handed to the
simulation service and job monitor, which need SLURM; those tests are marked ``slurm``.
"""

import json
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastmcp.exceptions import ToolError

from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseService
from compose_api.simulation.job_monitor import JobMonitor
from compose_api.simulation.simulation_service import SimulationServiceHpc
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.postgres_fixtures import register_prebuilt
from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio, pytest.mark.usefixtures("authenticated_identity_client")]

Start = Callable[..., Awaitable[VivaMcp]]

PREBUILT = "viva-pde-particle"  # the prebuilt environment environments.yaml declares
SIM_IMAGE = "ghcr.io/example/simulator@sha256:" + "0" * 64
ALICE, BOB = "auth0|viva-mcp-alice", "auth0|viva-mcp-bob"


def composite(*addresses: str) -> str:
    return json.dumps({"state": {f"s{i}": {"_type": "step", "address": a} for i, a in enumerate(addresses)}})


async def _refusal(server: VivaMcp, token: str | None, **arguments: Any) -> str:
    async with server.client(token) as c:
        with pytest.raises(ToolError) as refused:
            await c.call_tool("run_simulation", arguments)
    return str(refused.value)


async def test_a_document_the_registry_refuses_reaches_the_caller_with_each_address(
    viva_mcp: Start, fake_auth0: FakeAuth0
) -> None:
    """Falsifies: viva-mcp can't read this API's 400 ``Rejection`` body (message, violations), so a caller sees
    only "invalid" and cannot tell which address to change."""
    refused = await _refusal(
        await viva_mcp(), fake_auth0.token(sub=ALICE), document=composite("local:numpy.Solver", "local:!os.system")
    )
    listed = re.findall(r"^- (.+)$", refused, flags=re.MULTILINE)
    assert any("local:numpy.Solver" in line for line in listed), refused
    assert any("local:!os.system" in line for line in listed), refused


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"simulator": "nowhere"}, "unknown simulator 'nowhere'"),
        ({"interval": -1.0}, "Invalid interval time, it has to be between 0 and"),
    ],
)
async def test_a_refused_option_reaches_the_caller_with_this_apis_reason(
    viva_mcp: Start, fake_auth0: FakeAuth0, arguments: dict[str, Any], reason: str
) -> None:
    """Falsifies: a 400 whose detail is plain text loses its reason on the way through viva-mcp."""
    refused = await _refusal(
        await viva_mcp(), fake_auth0.token(sub=ALICE), document=composite("local:numpy.Solver"), **arguments
    )
    assert reason in refused


async def test_an_anonymous_upload_is_refused_before_it_reaches_this_api(
    viva_mcp: Start, database_service: DatabaseService
) -> None:
    """Falsifies: a hosted viva-mcp lets an anonymous caller upload a composite (which this API would run, public)."""
    before = len(await database_service.get_simulator_db().list_simulations())
    refused = await _refusal(await viva_mcp(), None, document=composite("local:numpy.Solver"))
    assert "needs a compose-api account" in refused
    assert len(await database_service.get_simulator_db().list_simulations()) == before


async def test_an_anonymous_cancel_is_refused_as_unauthenticated(viva_mcp: Start) -> None:
    """Falsifies: this API's 401 for an anonymous cancel reaches the caller as something else (a missing run, a
    server error), or the cancel goes through."""
    async with (await viva_mcp()).client() as c:
        with pytest.raises(ToolError, match="the API rejected this session's credentials"):
            await c.call_tool("cancel_simulation", {"simulation_id": 1})


@pytest.mark.xfail(
    strict=True,
    reason="viva-mcp gap: an anonymous caller is told its credentials were rejected and to check a CLI profile's "
    "auth0_domain; it has neither. Passes, and so fails here, once viva-mcp says cancelling needs signing in.",
)
async def test_an_anonymous_cancel_is_told_it_needs_to_sign_in(viva_mcp: Start) -> None:
    """Falsifies: this API's 401 for an anonymous cancel reaches an MCP caller as advice it can follow."""
    async with (await viva_mcp()).client() as c:
        with pytest.raises(ToolError) as refused:
            await c.call_tool("cancel_simulation", {"simulation_id": 1})
    assert "HTTP 401" in str(refused.value) or "sign in" in str(refused.value).lower()
    assert "profile" not in str(refused.value) and "credentials" not in str(refused.value)


@pytest_asyncio.fixture
async def accepting(
    database_service: DatabaseService,
    simulation_service_slurm: SimulationServiceHpc,
    job_monitor: JobMonitor,
    tmp_path: Path,
) -> AsyncGenerator[None]:
    """This API ready to queue a run: the prebuilt simulator registered, submissions staged under ``tmp_path``."""
    await register_prebuilt(database_service, PREBUILT, SIM_IMAGE)
    with override_settings(submission_staging_dir=str(tmp_path / "staging")):
        yield


@pytest.mark.slurm
@pytest.mark.usefixtures("accepting")
async def test_an_accepted_run_is_its_database_id_and_only_its_owner_cancels_it(
    viva_mcp: Start, fake_auth0: FakeAuth0, database_service: DatabaseService
) -> None:
    """Falsifies: the id viva-mcp returns is not the run's database id (the ``simulation_database_id`` bug), so
    status and cancel act on another run or none; or someone other than its owner can cancel a run."""
    server = await viva_mcp()
    alice, bob = fake_auth0.token(sub=ALICE), fake_auth0.token(sub=BOB)
    sims = database_service.get_simulator_db()
    before = {s.database_id for s in await sims.list_simulations()}
    async with server.client(alice) as c:
        started: dict[str, Any] = (
            await c.call_tool("run_simulation", {"document": composite("local:sim.Solver"), "simulator": PREBUILT})
        ).structured_content or {}
    simulation_id = started["simulation_id"]
    assert {s.database_id for s in await sims.list_simulations()} - before == {simulation_id}
    async with server.client(alice) as c:
        queued = (await c.call_tool("simulation_status", {"simulation_id": simulation_id})).structured_content
    assert queued == {"simulation_id": simulation_id, "status": {"status": "submitting", "record": None}}  # queued

    async with server.client(bob) as c:  # a signed-in caller's run is private: to anyone else it does not exist
        with pytest.raises(ToolError, match=r"DELETE /simulations/\d+ \(HTTP 404\)"):
            await c.call_tool("cancel_simulation", {"simulation_id": simulation_id})
    async with server.client(alice) as c:
        cancelled: dict[str, Any] = (
            await c.call_tool("cancel_simulation", {"simulation_id": simulation_id})
        ).structured_content or {}
        assert cancelled["result"]["withdrawn"] is True and cancelled["result"]["simulation_id"] == simulation_id
        status = (await c.call_tool("simulation_status", {"simulation_id": simulation_id})).structured_content
    assert "cancelled" in str(status).lower()
