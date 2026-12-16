"""The service's logging setup (compose_api/log_config.py): what its logs show of the requests the service makes."""

import logging
from collections.abc import Iterator

import httpx
import pytest

from compose_api.log_config import setup_logging

SIGNED = "https://blob.example.net/a.zip?sv=2023&sig=SECRETSIG&se=x"


@pytest.fixture
def configured() -> Iterator[None]:
    """The service's logging, as `setup_logging` makes it, undone afterwards."""
    root, httpx_logger, own = logging.getLogger(), logging.getLogger("httpx"), logging.getLogger("test_log_config")
    handlers, level, filters = list(root.handlers), root.level, list(httpx_logger.filters)
    setup_logging(own)
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        httpx_logger.filters[:] = filters
        own.handlers.clear()


def test_the_log_shows_no_signature_for_a_redirect_to_a_signed_url(
    configured: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Falsified if httpx's own line for a request, one for each hop of a redirect, reached any handler of the root
    logger (the console among them) with the query of the signed blob URL an artifact download is sent on to: the
    signature is a credential for the zip."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.example.net":
            return httpx.Response(200, content=b"zip")
        return httpx.Response(302, headers={"Location": SIGNED})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        assert client.get("https://api.example.net/zip").content == b"zip"
    shown = caplog.text
    assert "GET https://api.example.net/zip" in shown and "GET https://blob.example.net/a.zip " in shown
    assert "SECRETSIG" not in shown and "sig=" not in shown
