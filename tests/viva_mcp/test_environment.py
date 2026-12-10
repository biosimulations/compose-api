"""The guard on viva-mcp's environment: a test can point viva-mcp only at this machine (or, explicitly, at the
deployed service's published address), and never hand it a token, whatever is in the developer's shell.

Needs neither viva-mcp nor Docker, so it runs everywhere."""

from collections.abc import Callable

import pytest
from compose_api_client.ext import DEFAULT_URL

from tests.fixtures.viva_mcp_fixtures import PUBLIC_URL, viva_mcp_environment

REFUSED: dict[str, Callable[[], object]] = {
    "another host": lambda: viva_mcp_environment("http://10.0.0.5:8000"),
    "a name for this machine": lambda: viva_mcp_environment("http://localhost:8000"),
    "this machine's address hiding another host": lambda: viva_mcp_environment("http://127.0.0.1:1@compose.example"),
    "production, not asked for": lambda: viva_mcp_environment(DEFAULT_URL),
    "production with run tools on": lambda: viva_mcp_environment(DEFAULT_URL, production=True, VIVA_MCP_COMPUTE="on"),
    "another host, as production": lambda: viva_mcp_environment("https://compose.example", production=True),
    "a token": lambda: viva_mcp_environment(
        "http://127.0.0.1:1",
        COMPOSE_API_TOKEN="t",  # noqa: S106 -- the setting being refused, not a credential
    ),
    "another service": lambda: viva_mcp_environment("http://127.0.0.1:1", COMPOSE_API_URL="https://compose.example"),
    "another public address": lambda: viva_mcp_environment("http://127.0.0.1:1", VIVA_MCP_PUBLIC_COMPOSE_URL="x"),
    "local mode": lambda: viva_mcp_environment("http://127.0.0.1:1", VIVA_MCP_HOSTED="0"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_an_unsafe_target_or_identity_is_refused(case: str) -> None:
    """Falsifies: a test can send viva-mcp somewhere other than this machine, or as someone."""
    with pytest.raises(ValueError, match="may not"):
        REFUSED[case]()


def test_the_developers_shell_never_reaches_viva_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsifies: a ``COMPOSE_API_TOKEN`` (or any other setting) exported in the developer's shell is inherited."""
    monkeypatch.setenv("COMPOSE_API_TOKEN", "a-real-token-in-the-shell")
    monkeypatch.setenv("COMPOSE_API_URL", DEFAULT_URL)
    env = viva_mcp_environment("http://127.0.0.1:1")
    assert "COMPOSE_API_TOKEN" not in env
    assert env["COMPOSE_API_URL"] == "http://127.0.0.1:1" and env["VIVA_MCP_PUBLIC_COMPOSE_URL"] == PUBLIC_URL
    assert {k for k in env if not k.startswith("VIVA_MCP_")} <= {
        "COMPOSE_API_URL",
        "PATH",
        "SYSTEMROOT",
        "TMPDIR",
        "TEMP",
        "TMP",
    }


def test_production_is_reached_only_with_run_tools_off() -> None:
    """Falsifies: viva-mcp pointed at the deployed service could start runs there (curated runs need no account)."""
    env = viva_mcp_environment(DEFAULT_URL, production=True)
    assert env["VIVA_MCP_COMPUTE"] == "off" and env["COMPOSE_API_URL"] == DEFAULT_URL
