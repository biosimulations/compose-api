"""Who viva-mcp says the caller is, read from this API's ``/health`` and ``/auth/me``.

viva-mcp hands a caller's bearer token to the API on each request and asks ``/auth/me`` once whether it is valid: an
accepted token gets its own rate limit, anything else shares the anonymous one. These pin that against the real
verifier, with tokens signed by the fake Auth0 tenant.
"""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.shared.exceptions import MCPError

from compose_api.version import __version__
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio]

Start = Callable[..., Awaitable[VivaMcp]]


async def _whoami(server: VivaMcp, token: str | None = None) -> dict[str, Any]:
    async with server.client(token) as c:
        data: dict[str, Any] = (await c.call_tool("whoami", {})).data
        return data


async def test_whoami_anonymous_reads_this_apis_health(viva_mcp: Start) -> None:
    """Falsifies: viva-mcp cannot read this version's /health, or misreports an anonymous caller."""
    me = await _whoami(await viva_mcp())
    assert me["hosted"] is True and me["principal"] is None
    assert me["token_source"] == "anonymous"  # noqa: S105 -- where the token came from, not a token
    assert me["health"]["version"] == __version__


@pytest.mark.usefixtures("authenticated_identity_client")
async def test_whoami_with_a_token_resolves_it_through_auth_me(viva_mcp: Start, fake_auth0: FakeAuth0) -> None:
    """Falsifies: a caller's bearer token doesn't reach this API, or viva-mcp can't read /auth/me's principal."""
    me = await _whoami(await viva_mcp(), fake_auth0.token(sub="auth0|viva-mcp-whoami"))
    assert me["token_source"] == "request"  # noqa: S105 -- where the token came from, not a token
    assert me["principal"]["subject"] == "auth0|viva-mcp-whoami" and "user" in me["principal"]["roles"]


@pytest.mark.usefixtures("authenticated_identity_client")
async def test_an_invalid_token_gets_this_apis_refusal(viva_mcp: Start, fake_auth0: FakeAuth0) -> None:
    """Falsifies: a token this API refuses is reported as a principal, or its 401 is lost on the way (the client
    reads a 401 as these rejected credentials; a 404, a 500 or a lost connection reads otherwise)."""
    forged = fake_auth0.token(sub="auth0|forged", aud="https://someone-else.test")
    me = await _whoami(await viva_mcp(), forged)
    assert me["principal"] is None
    assert me["principal_error"].startswith("the API rejected this session's credentials")


@pytest.mark.usefixtures("authenticated_identity_client")
async def test_only_a_token_this_api_accepts_gets_its_own_rate_limit(viva_mcp: Start, fake_auth0: FakeAuth0) -> None:
    """Falsifies: viva-mcp grants its per-token allowance without asking /auth/me, or never grants it.

    The anonymous allowance is set to 4 requests and a token's to 30. A token is checked on its first request, which
    is charged to the anonymous allowance; after that only an accepted token draws on its own.
    """
    server = await viva_mcp(VIVA_MCP_ANON_BURST="4", VIVA_MCP_ANON_RPS="0.001")
    good = fake_auth0.token(sub="auth0|viva-mcp-limits")
    forged = fake_auth0.token(sub="auth0|forged", aud="https://someone-else.test")

    async with server.client(good) as c:  # opening a session is itself a few requests
        for _ in range(12):
            await c.call_tool("orient", {})

    async with server.client(forged) as c:
        with pytest.raises(MCPError, match="Rate limit exceeded for anonymous callers"):
            for _ in range(12):
                await c.call_tool("orient", {})
