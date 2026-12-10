"""Callers sharing one viva-mcp process: each request acts as its own caller, and the server's log keeps what
callers send to themselves.

viva-mcp serves every caller from one process, running each tool call in a worker thread with the request's token
taken from its headers; a token leaking from one request to another would show another caller's private runs.
"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from tests.api.test_authorization import ALICE, BOB
from tests.fixtures.auth_fixtures import FakeAuth0
from tests.fixtures.viva_mcp_fixtures import VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio, pytest.mark.usefixtures("authenticated_identity_client")]

Start = Callable[..., Awaitable[VivaMcp]]
ROUNDS = 8


async def _sees(server: VivaMcp, token: str | None, simulation_id: int) -> list[bool]:
    """Whether this caller can read the run, asked ``ROUNDS`` times in one session."""
    seen = []
    async with server.client(token) as c:
        for _ in range(ROUNDS):
            try:
                await c.call_tool("simulation_detail", {"simulation_id": simulation_id})
                seen.append(True)
            except ToolError as e:
                assert "HTTP 404" in str(e), e
                seen.append(False)
    return seen


async def test_concurrent_callers_each_act_only_as_themselves(
    viva_mcp: Start,
    fake_auth0: FakeAuth0,
    ingested: tuple[int, Path],
) -> None:
    """Falsifies: one request's token serves another's, so bob or an anonymous caller reads alice's private run,
    or alice is refused her own, while all three are in flight together."""
    simulation_id, _ = ingested
    server = await viva_mcp()
    alice, bob, anonymous = await asyncio.gather(
        _sees(server, fake_auth0.token(sub=ALICE.subject), simulation_id),
        _sees(server, fake_auth0.token(sub=BOB.subject), simulation_id),
        _sees(server, None, simulation_id),
    )
    assert alice == [True] * ROUNDS
    assert bob == [False] * ROUNDS and anonymous == [False] * ROUNDS


@pytest.mark.usefixtures("recorded_sources")
async def test_the_log_names_tools_but_never_tokens_or_what_callers_searched_for(
    viva_mcp: Start, fake_auth0: FakeAuth0
) -> None:
    """Falsifies: viva-mcp's hosted log (or the HTTP client logging under it) records a caller's bearer token or
    the words they searched for, which the hosted log promises to keep out."""
    token = fake_auth0.token(sub=ALICE.subject)
    searched_words = "tetracycline-repressor-xq7"
    server = await viva_mcp()
    for caller in (token, None):
        async with server.client(caller) as c:
            shown: Any = (await c.call_tool("search_biomodels", {"query": searched_words})).structured_content
            assert shown["models"], "the search answered nothing, so its words may never have been sent"
            await c.call_tool("whoami", {})

    log = server.log_text()
    assert "tool_call tool='search_biomodels' caller=token" in log
    assert "tool_call tool='search_biomodels' caller=anonymous" in log
    assert searched_words not in log
    assert token not in log and token.split(".")[2] not in log
    assert "Bearer" not in log
