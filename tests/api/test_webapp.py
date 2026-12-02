import base64
import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from dotenv import dotenv_values
from fastapi import FastAPI
from httpx import ASGITransport
from pydantic import ValidationError

from compose_api.api.main import app as main_app
from compose_api.api.webapp import (
    MAX_CSP_REPORT_BYTES,
    SPA_FALLBACK,
    content_security_policy,
    inline_script_hashes,
    mount_webapp,
)
from compose_api.config import Settings, get_settings, override_settings
from compose_api.db.database_service import DatabaseService
from compose_api.observability.datasets import DATASET_KINDS
from tests.fixtures.postgres_fixtures import register_prebuilt

SHELL = "<html>spa shell</html>"
RKE_ENV = Path(__file__).parents[2] / "kustomize" / "config" / "compose-api-rke" / "api.env"


@pytest_asyncio.fixture
async def webapp_client(tmp_path: Path) -> AsyncGenerator[httpx.AsyncClient]:
    (tmp_path / SPA_FALLBACK).write_text(SHELL)
    (tmp_path / "index.html").write_text(SHELL)
    (tmp_path / "_nuxt").mkdir()
    (tmp_path / "_nuxt" / "entry.js").write_text("console.log(1)")
    app = FastAPI()
    assert mount_webapp(app, tmp_path)
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield client


@pytest.mark.asyncio
async def test_root_redirects_to_the_webapp(webapp_client: httpx.AsyncClient) -> None:
    for path in ("/", "/ui"):
        response = await webapp_client.get(path)
        assert response.status_code == 307
        assert response.headers["location"] == "/ui/"


@pytest.mark.asyncio
async def test_webapp_serves_files_and_the_shell_for_client_routes(webapp_client: httpx.AsyncClient) -> None:
    assert (await webapp_client.get("/ui/")).text == SHELL
    assert (await webapp_client.get("/ui/_nuxt/entry.js")).text == "console.log(1)"
    # A deep link the client router owns loads the app instead of a 404.
    deep = await webapp_client.get("/ui/simulations/5")
    assert deep.status_code == 200
    assert deep.text == SHELL


@pytest.mark.asyncio
async def test_missing_asset_is_still_404(webapp_client: httpx.AsyncClient) -> None:
    assert (await webapp_client.get("/ui/_nuxt/missing.js")).status_code == 404


def test_without_a_build_only_the_config_and_report_endpoints_are_added(tmp_path: Path) -> None:
    app = FastAPI()
    assert not mount_webapp(app, tmp_path / "absent")
    assert [getattr(r, "path", None) for r in app.routes][-2:] == ["/webapp/config", "/webapp/csp-report"]


@pytest.mark.asyncio
async def test_webapp_config_publishes_login_settings_and_simulator_names(
    http_api_client: httpx.AsyncClient, database_service: DatabaseService
) -> None:
    """The prebuilt environments a run may name: those with a registered default version (D8.3)."""
    await register_prebuilt(database_service, "viva-pde-particle", "ghcr.io/example/pde@sha256:" + "2" * 64)
    with override_settings(auth0_spa_client_id="spa-client", max_long_run_interval_time=86400.0):
        response = await http_api_client.get("/webapp/config")
    assert response.status_code == 200
    assert response.json() == {
        "auth0_domain": get_settings().auth0_domain,
        "auth0_audience": get_settings().auth0_audience,
        "auth0_client_id": "spa-client",
        "prebuilt_simulators": ["viva-pde-particle"],
        "dataset_kinds": DATASET_KINDS,
        "max_interval_time": 1000.0,
        "max_long_run_interval_time": 86400.0,
    }
    assert "results-bundle" in DATASET_KINDS
    assert "file" in DATASET_KINDS


def test_webapp_routes_are_not_api_operations() -> None:
    paths = main_app.openapi()["paths"]
    assert "/webapp/config" not in paths
    assert "/webapp/csp-report" not in paths
    assert "/" not in paths


INLINE = "window.__NUXT__={};"
PAGE = (
    '<html><script type="importmap">{"imports":{}}</script><script type="module" src="/ui/_nuxt/e.js"></script>'
    f'<script>{INLINE}</script><script type="application/json" id="__NUXT_DATA__">[1]</script></html>'
)


def test_inline_scripts_are_hashed_and_data_blocks_are_not(tmp_path: Path) -> None:
    (tmp_path / SPA_FALLBACK).write_text(PAGE)
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "index.html").write_text(f"<script>{INLINE}</script>")
    hashes = inline_script_hashes(tmp_path)
    expected = {
        "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
        for body in ('{"imports":{}}', INLINE)
    }
    assert set(hashes) == expected  # the import map and the config script, each once; not the src or JSON ones


def test_the_policy_names_only_this_origin_and_the_tenant() -> None:
    policy = dict(
        part.split(" ", 1) for part in content_security_policy("tenant.auth0.com", ["'sha256-x'"]).split("; ")
    )
    assert policy["script-src"] == "'self' 'sha256-x'"
    assert policy["connect-src"] == "'self' https://tenant.auth0.com"
    assert policy["frame-src"] == "https://tenant.auth0.com"
    assert policy["frame-ancestors"] == "'none'"
    assert policy["object-src"] == "'none'"
    assert policy["report-uri"] == "/webapp/csp-report"
    # Without a tenant there is nothing to sign in with, and nothing to frame.
    assert content_security_policy("", []).count("https://") == 0


def _policy(*origins: str) -> dict[str, str]:
    text = content_security_policy("tenant.auth0.com", ["'sha256-x'"], origins)
    return dict(part.split(" ", 1) for part in text.split("; "))


def test_the_policy_lets_connections_reach_the_named_document_origins_and_nothing_else() -> None:
    named = _policy("https://org.github.io", "https://docs.example:8443")
    assert named["connect-src"] == "'self' https://tenant.auth0.com https://org.github.io https://docs.example:8443"
    # an origin to read a document from is not one to run scripts from, frame, or load anything else from
    assert {k: v for k, v in named.items() if k != "connect-src"} == {
        k: v for k, v in _policy().items() if k != "connect-src"
    }
    assert "github.io" not in " ".join(v for k, v in named.items() if k != "connect-src")
    assert _policy()["connect-src"] == "'self' https://tenant.auth0.com"


@pytest.mark.asyncio
async def test_the_served_policy_carries_the_configured_document_origins(webapp_client: httpx.AsyncClient) -> None:
    with override_settings(webapp_csp_enforce=True, webapp_document_origins=["https://org.github.io"]):
        policy = (await webapp_client.get("/ui/")).headers["content-security-policy"]
    assert "connect-src 'self'" in policy
    assert " https://org.github.io;" in policy


@pytest.mark.asyncio
async def test_the_report_only_policy_carries_the_document_origins_too(webapp_client: httpx.AsyncClient) -> None:
    # Before the policy is enforced, the reports must be measured against the policy that will be.
    with override_settings(webapp_csp_enforce=False, webapp_document_origins=["https://org.github.io"]):
        headers = (await webapp_client.get("/ui/")).headers
    assert " https://org.github.io;" in headers["content-security-policy-report-only"]
    assert "content-security-policy" not in headers


@pytest.mark.parametrize(
    "origin",
    [
        "https://*.github.io",
        "https://org.github.io/",
        "https://org.github.io/pages",
        "https://org.github.io?x=1",
        "https://user@org.github.io",
        "http://org.github.io",
        "org.github.io",
        "https://",
        "*",
        "",
        # a source list is split on spaces and `;`, so each of these names more than one host or another directive
        "https://org.github.io https:",
        "https://org.github.io 'unsafe-eval'",
        "https://org.github.io;base-uri https:",
        "https://org.github.io ",
        "https://org.github.io;",
        "https://org.github.io'",
        'https://org.github.io"',
        "https://org.github.io,",
        # inside the host, where a rule about the last character would not look
        "https://org;base-uri.github.io",
        "https://org's.github.io",
        'https://org"x.github.io',
        "https://org,x.github.io",
        "https://org x.github.io",
        "https://org_x.github.io",
        "https://org.github.io\n",
        "https://org.github.io\x00",
        # not a host a browser would send as an origin
        "https://ORG.github.io",
        "https://%2a.github.io",
        "https://-org.github.io",
        "https://org..github.io",
        "https://[::1]",
        "https://org.github.io:",
        "https://org.github.io:abc",
        "https://org.github.io:0",
        "https://org.github.io:65536",
        "https://org.github.io:443:80",
    ],
)
def test_a_document_origin_that_is_not_one_exact_https_origin_is_refused(origin: str) -> None:
    # A wildcard, a path or a plain-http origin would widen what the UI's scripts can send to, so the deployment fails
    # to start rather than serve it.
    with pytest.raises(ValidationError, match="WEBAPP_DOCUMENT_ORIGINS must hold exact https origins"):
        Settings(webapp_document_origins=[origin])


def test_the_production_document_origins_load_as_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # The value the production overlay sets, parsed from that file as the deployment's environment gives it.
    value = dotenv_values(RKE_ENV)["WEBAPP_DOCUMENT_ORIGINS"]
    assert value
    monkeypatch.setenv("WEBAPP_DOCUMENT_ORIGINS", value)
    assert Settings().webapp_document_origins == ["https://vivarium-collective.github.io"]


def test_no_document_origin_is_named_by_default() -> None:
    # the declared default, not whatever this machine's env files say
    assert Settings.model_fields["webapp_document_origins"].default == []


@pytest.mark.parametrize(
    "origin", ["https://vivarium-collective.github.io", "https://docs.example:8443", "https://x:65535"]
)
def test_an_exact_https_origin_is_taken(origin: str) -> None:
    assert Settings(webapp_document_origins=[origin]).webapp_document_origins == [origin]


@pytest.mark.asyncio
async def test_every_ui_response_carries_the_security_headers(webapp_client: httpx.AsyncClient) -> None:
    for path in ("/ui/", "/ui/simulations/5", "/ui/_nuxt/entry.js"):
        headers = (await webapp_client.get(path)).headers
        assert "script-src 'self'" in headers["content-security-policy-report-only"], path
        assert "content-security-policy" not in headers, path
        assert headers["x-frame-options"] == "DENY"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"
    with override_settings(webapp_csp_enforce=True):
        headers = (await webapp_client.get("/ui/")).headers
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert "content-security-policy-report-only" not in headers


@pytest.mark.asyncio
async def test_csp_reports_are_accepted_and_capped(
    webapp_client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    report = '{"csp-report":{"violated-directive":"script-src","blocked-uri":"inline"}}'
    response = await webapp_client.post(
        "/webapp/csp-report", content=report, headers={"content-type": "application/csp-report"}
    )
    assert response.status_code == 204
    assert "violated-directive" in caplog.text
    caplog.clear()
    huge = await webapp_client.post("/webapp/csp-report", content=b"x" * (MAX_CSP_REPORT_BYTES * 4))
    assert huge.status_code == 204
    logged = next(r.getMessage() for r in caplog.records if "CSP violation" in r.getMessage())
    assert len(logged) < MAX_CSP_REPORT_BYTES + 100
