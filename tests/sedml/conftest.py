"""Shared by the SED-ML route tests: a client on the app. The recorded sources, the recorded runs and the
translator's presence live in ``tests/fixtures/sources_fixtures.py``; the names are re-exported here for the tests
that import them from this module."""

from collections.abc import AsyncGenerator

import httpx
import pytest_asyncio
from httpx import ASGITransport

from compose_api.api.main import app
from tests.fixtures.sources_fixtures import PROJECT, needs_translator

__all__ = ["PROJECT", "needs_translator"]


@pytest_asyncio.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        yield c
