"""viva-mcp against the deployed service, read-only and anonymous, as tests/client/test_ext_live.py does for the
client: it catches the deployed API drifting from what viva-mcp reads before a caller does. Only under
``--slurm-backend cluster`` (it needs the network path to compose.cam.uchc.edu); it submits nothing."""

from typing import Any

import pytest

from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.slurm, pytest.mark.cluster_only, pytest.mark.asyncio]


async def test_viva_mcp_reads_the_deployed_service(viva_mcp_on_production: VivaMcp) -> None:
    """Falsifies: the deployed API no longer answers the routes viva-mcp reads, in shapes it can parse."""
    async with viva_mcp_on_production.client() as c:
        me: dict[str, Any] = (await c.call_tool("whoami", {})).structured_content or {}
        assert me["health"]["version"]
        assert me["token_source"] == "anonymous"  # noqa: S105 -- where the token came from, not a token
        catalog: dict[str, Any] = (await c.call_tool("catalog", {})).structured_content or {}
        assert catalog["catalog"]
        found: dict[str, Any] = (
            await c.call_tool("search_biomodels", {"query": "repressilator", "limit": 3})
        ).structured_content or {}
        assert found["models"]
        status: dict[str, Any] = (await c.call_tool("simulation_status", {"simulation_id": 0})).structured_content or {}
        assert status["status"]["status"] == "submitting"  # no simulation 0: a 404, read as "no job yet"
