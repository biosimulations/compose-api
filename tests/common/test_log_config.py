"""The service's logging setup (compose_api/log_config.py): what its logs show of the requests the service makes."""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

import httpx
import pytest

from compose_api.log_config import setup_logging

SIGNED = "https://blob.example.net/a.zip?sv=2023&sig=SECRETSIG&se=x"


class _Capture(logging.Handler):
    """Every record's text, as a handler sees it. Installed in front of the console handler: a record is scrubbed for
    this handler only if the scrubbing happens before any handler (on a logger), not in the console handler's own
    filter."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.shown: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.shown.append(self.format(record))


@pytest.fixture
def service_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., _Capture]]:
    """`setup_logging` as the service runs it (at the given LOGGER_LEVEL), with a capturing handler in front of the
    console's; everything it changes is undone afterwards."""
    root, httpx_logger = logging.getLogger(), logging.getLogger("httpx")
    httpcore_logger, own = logging.getLogger("httpcore"), logging.getLogger("test_log_config")
    handlers, level, filters = list(root.handlers), root.level, list(httpx_logger.filters)
    httpcore_level = httpcore_logger.level
    capture = _Capture()

    def start(level_name: str = "INFO") -> _Capture:
        monkeypatch.setenv("LOGGER_LEVEL", level_name)
        setup_logging(own)
        root.handlers.insert(0, capture)
        return capture

    try:
        yield start
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        httpx_logger.filters[:] = filters
        httpcore_logger.setLevel(httpcore_level)
        own.handlers.clear()


def test_the_log_shows_no_signature_for_a_redirect_to_a_signed_url(service_logging: Callable[..., _Capture]) -> None:
    """Falsified if httpx's own line for a request, one for each hop of a redirect, reached any handler of the root
    logger (one running before the console's among them) with the query of the signed blob URL an artifact download
    is sent on to: the signature is a credential for the zip."""
    capture = service_logging()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blob.example.net":
            return httpx.Response(200, content=b"zip")
        return httpx.Response(302, headers={"Location": SIGNED})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        assert client.get("https://api.example.net/zip").content == b"zip"
    shown = "\n".join(capture.shown)
    assert "GET https://api.example.net/zip" in shown and "GET https://blob.example.net/a.zip " in shown
    assert "SECRETSIG" not in shown and "sig=" not in shown


class _SignedRedirect(BaseHTTPRequestHandler):
    """A server that answers /zip with a redirect to a signed URL on itself and serves that URL."""

    def do_GET(self) -> None:
        if self.path.startswith("/blob/"):
            self.send_response(200)
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"zip")
        else:
            self.send_response(302)
            port = cast(ThreadingHTTPServer, self.server).server_port
            self.send_header("Location", f"http://127.0.0.1:{port}/blob/a.zip?sig=SECRETSIG")
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the signature http.server calls
        return


@contextmanager
def _signed_redirect_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SignedRedirect)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _download(base: str) -> None:
    with httpx.Client(follow_redirects=True, trust_env=False, timeout=10) as client:
        assert client.get(f"{base}/zip").content == b"zip"


def test_even_a_debug_log_shows_no_signature_for_a_real_redirect(service_logging: Callable[..., _Capture]) -> None:
    """Falsified if, with the service's log at DEBUG, any handler saw the signed URL's query on a real request:
    httpcore, below httpx, logs each response's headers at DEBUG, and a redirect's Location is one. The shipped
    console shows INFO and up, so nothing leaks today; this holds it for whoever turns DEBUG on. The control at the
    end proves the probe can see such a line: with httpcore at DEBUG again the same request shows the signature."""
    capture = service_logging("DEBUG")
    with _signed_redirect_server() as base:
        _download(base)
        scrubbed = "\n".join(capture.shown)
        assert "GET http://127.0.0.1:" in scrubbed, "the probe saw httpx's lines at all"
        assert "SECRETSIG" not in scrubbed and "sig=" not in scrubbed

        capture.shown.clear()
        logging.getLogger("httpcore").setLevel(logging.DEBUG)
        _download(base)
    assert "SECRETSIG" in "\n".join(capture.shown), "the probe can see a signature when httpcore's DEBUG line is shown"
