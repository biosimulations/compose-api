"""viva-mcp, the MCP server that fronts this API for Claude, run against the real app.

compose-api is served by uvicorn inside the test's own event loop, so the app shares the test's database fixtures
exactly as the in-process tests do; viva-mcp runs as a separate process, started from its own command line, and
reaches the app over a socket. viva-mcp's client is synchronous, so it cannot use ``ASGITransport``; a real socket
is the only path that leaves the app on the loop its database engine belongs to.

Both listen on 127.0.0.1 only. viva-mcp's environment is built from nothing: no ``COMPOSE_API_TOKEN`` from the
developer's shell, and ``COMPOSE_API_URL`` always this test's server, so a test can never reach production by
accident. viva-mcp is an optional dependency group (``uv sync --group viva-mcp``); without it, tests marked
``needs_viva_mcp`` skip with that instruction. fastmcp, its client, is imported only when a test asks for one.
"""

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
import urllib.parse
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import uvicorn

from compose_api.api.main import app
from tests.fixtures.cli_fixtures import free_port

if TYPE_CHECKING:
    from fastmcp import Client

LOOPBACK = "127.0.0.1"
PUBLIC_URL = "https://compose.test"
"""What viva-mcp tells callers its download links start with; never contacted."""

#: The hosted limits production runs with (viva-mcp's deploy/kustomize/vxrails/deployment.yaml).
PRODUCTION_LIMITS = {
    "VIVA_MCP_COMPUTE": "on",
    "VIVA_MCP_ANON_RPS": "20",
    "VIVA_MCP_ANON_BURST": "100",
    "VIVA_MCP_RATE_RPS": "5",
    "VIVA_MCP_RATE_BURST": "30",
    "VIVA_MCP_RUNS_PER_HOUR": "60",
    "VIVA_MCP_RUN_BURST": "10",
}

#: Settings a test may not hand viva-mcp: they decide which service it talks to, and as whom.
_FIXED = frozenset({"COMPOSE_API_URL", "COMPOSE_API_TOKEN", "VIVA_MCP_PUBLIC_COMPOSE_URL", "VIVA_MCP_HOSTED"})


def viva_mcp_command() -> Path:
    """The ``viva-mcp`` console script installed beside this interpreter."""
    return Path(sys.executable).parent / ("viva-mcp.exe" if os.name == "nt" else "viva-mcp")


needs_viva_mcp = pytest.mark.skipif(
    not viva_mcp_command().exists(), reason="viva-mcp is not installed (uv sync --group viva-mcp)"
)


def viva_mcp_environment(compose_api_url: str, *, production: bool = False, **settings: str) -> dict[str, str]:
    """viva-mcp's whole environment: the system's search path, the test's server, production's limits.

    ``production`` allows exactly the deployed service's published address instead of this machine, for the
    read-only checks marked ``cluster_only``: no token is ever passed, so viva-mcp acts there as an anonymous caller,
    its run tools are switched off (``VIVA_MCP_COMPUTE=off``), and no other setting is accepted.
    """
    from compose_api_client.ext import DEFAULT_URL

    refused = set(settings) if production else _FIXED & settings.keys()
    if refused:
        raise ValueError(f"a test may not set {sorted(refused)} for viva-mcp")
    parts = urllib.parse.urlsplit(compose_api_url)
    loopback = parts.scheme == "http" and parts.hostname == LOOPBACK and parts.username is None
    if not (compose_api_url == DEFAULT_URL if production else loopback):
        raise ValueError(f"viva-mcp may not be pointed at {compose_api_url}")
    env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP") if name in os.environ}
    env |= PRODUCTION_LIMITS | settings | ({"VIVA_MCP_COMPUTE": "off"} if production else {})
    env |= {"COMPOSE_API_URL": compose_api_url, "VIVA_MCP_PUBLIC_COMPOSE_URL": PUBLIC_URL}
    return env


@pytest_asyncio.fixture
async def compose_api_server() -> AsyncGenerator[str]:
    """The app, served on a loopback port from this test's event loop. Like ``ASGITransport``, it runs no lifespan:
    the services are whatever the test's fixtures set. The socket is bound here, so no other process can take the port
    between choosing and binding it, and uvicorn leaves the process's logging configuration alone."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((LOOPBACK, 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, log_level="warning"))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(20):
            while not server.started:
                if serving.done():
                    serving.result()  # raises what stopped it
                    raise RuntimeError("uvicorn stopped before it started serving")
                await asyncio.sleep(0.01)
        yield f"http://{LOOPBACK}:{port}"
    finally:
        server.should_exit = True
        await serving
        sock.close()


@dataclass(frozen=True)
class VivaMcp:
    """One running viva-mcp process."""

    url: str
    log: Path

    def client(self, token: str | None = None) -> "Client[Any]":
        """An MCP client over streamable HTTP; with ``token``, each request carries it as a bearer header."""
        from fastmcp import Client
        from fastmcp.client.transports import StreamableHttpTransport

        headers = {"Authorization": f"Bearer {token}"} if token else None
        return Client(StreamableHttpTransport(self.url, headers=headers), timeout=60)

    def log_text(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")


async def _until_listening(port: int, process: subprocess.Popen[bytes], log: Path, deadline_s: float = 20.0) -> None:
    loop = asyncio.get_running_loop()
    give_up = loop.time() + deadline_s
    while loop.time() < give_up:
        if process.poll() is not None:
            raise RuntimeError(f"viva-mcp exited ({process.returncode}):\n{log.read_text(errors='replace')}")
        with contextlib.suppress(OSError), socket.create_connection((LOOPBACK, port), timeout=0.2):
            return
        await asyncio.sleep(0.05)
    raise RuntimeError(f"viva-mcp did not listen on {port} within {deadline_s} s:\n{log.read_text(errors='replace')}")


@pytest_asyncio.fixture
async def viva_mcp(compose_api_server: str, tmp_path: Path) -> AsyncIterator[Callable[..., Awaitable[VivaMcp]]]:
    """Starts viva-mcp processes against this test's server: ``await viva_mcp(**settings)``.

    Each call is a fresh process, so rate limits, the run budget and remembered tokens never carry over between
    tests. ``settings`` are extra environment variables (for example a lower run budget); the ones that decide where
    viva-mcp connects and as whom are refused. Every process is stopped when the test ends.
    """
    async with _processes(compose_api_server, tmp_path) as start:
        yield start


@pytest_asyncio.fixture
async def viva_mcp_on_production(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[VivaMcp]:
    """One viva-mcp process against the deployed service: anonymous, run tools off, and only under
    ``--slurm-backend cluster`` (the network path to compose.cam.uchc.edu), whichever test asks for it."""
    from compose_api_client.ext import DEFAULT_URL

    if "cluster" not in request.config.getoption("--slurm-backend"):
        pytest.skip("needs the deployed service: rerun with --slurm-backend cluster")

    async with _processes(DEFAULT_URL, tmp_path, production=True) as start:
        yield await start()


@contextlib.asynccontextmanager
async def _processes(
    compose_api_url: str, tmp_path: Path, *, production: bool = False
) -> AsyncIterator[Callable[..., Awaitable[VivaMcp]]]:
    started: list[subprocess.Popen[bytes]] = []

    async def start(**settings: str) -> VivaMcp:
        port = free_port()
        log = tmp_path / f"viva-mcp-{len(started)}.log"
        with log.open("wb") as out:
            process = subprocess.Popen(  # noqa: S603 (our own console script, fixed arguments)
                [str(viva_mcp_command()), "--transport", "http", "--host", LOOPBACK, "--port", str(port)],
                env=viva_mcp_environment(compose_api_url, production=production, **settings),
                stdout=out,
                stderr=subprocess.STDOUT,
                cwd=tmp_path,  # no .env file (fastmcp reads FASTMCP_* settings from one) can reach it
            )
        started.append(process)
        await _until_listening(port, process, log)
        return VivaMcp(url=f"http://{LOOPBACK}:{port}/mcp", log=log)

    try:
        yield start
    finally:
        for process in started:
            process.terminate()
        for process in started:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
