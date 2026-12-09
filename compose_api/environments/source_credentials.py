"""Read access to private repositories, for the Jobs that fetch them (docs/plan-private-repo-usage.md, section C).

A registry entry with an ``access_role`` is a private repository. The service keeps no credential for it. A GitHub
App, installed on the repository's organization for selected repositories only, mints an installation token when a
Job needs one: read-only (``contents: read``), scoped to exactly the private repositories that version installs, and
valid for an hour. A Job receives the token in a Secret of its own (``build_k8s.credentials_secret``), never in its
spec, and git reads it through a credential helper that only answers ``get``. The token is never logged.
"""

import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from compose_api.config import get_settings
from compose_api.environments.github_app import GITHUB_API, GitHubApp, GitHubAppError

logger = logging.getLogger(__name__)

# A cached token is reused only while it outlives what it is handed to: a lock Job runs for 30 minutes at most (a
# build asks for more: build_k8s.BUILD_TOKEN_LIFETIME_SECONDS).
MIN_LIFETIME_SECONDS = 40 * 60
# What requests to GitHub go through when set: the test seam, as `authentication.JwksCache`'s `transport` is.
transport: httpx.AsyncBaseTransport | None = None


class SourceCredentialsError(Exception):
    """No token could be had for a version's private repositories: a 503, with no version recorded for it."""


@dataclass(frozen=True, order=True)
class PrivateSource:
    """A private repository a version installs: its URL as its entry gives it, and the commit it is pinned to."""

    url: str
    commit: str

    @property
    def repository(self) -> tuple[str, str]:
        """Its organization and name. `SourceCredentialsError` for anything but a repository on github.com."""
        parsed = urlparse(self.url)
        parts = parsed.path.strip("/").removesuffix(".git").split("/")
        if parsed.scheme != "https" or parsed.hostname != "github.com" or len(parts) != 2 or not all(parts):
            raise SourceCredentialsError(f"{self.url} is not a GitHub repository, the only kind fetched privately")
        return parts[0], parts[1]


def private_sources(entries: Iterable[Mapping[str, Any]]) -> tuple[PrivateSource, ...]:
    """The private repositories among a version's recorded entries (``pixi.ComposedSpec.as_json``): each entry with an
    access role that installs from git."""
    found = set()
    for entry in entries:
        install = entry.get("install") or {}
        if entry.get("access_role") and install.get("git"):
            found.add(PrivateSource(url=str(install["git"]), commit=str(install["commit"])))
    return tuple(sorted(found))


_tokens: dict[tuple[str, ...], tuple[str, float]] = {}


async def token_for(sources: Iterable[PrivateSource], min_lifetime: int = MIN_LIFETIME_SECONDS) -> str:
    """An installation token that reads ``sources`` and nothing else, minted by the GitHub App (or one minted for the
    same repositories that still has ``min_lifetime`` seconds to live). `SourceCredentialsError` when this deployment
    has no App, the repositories span organizations, or GitHub refuses."""
    repositories = readable(sources)
    key = tuple(f"{owner}/{name}" for owner, name in repositories)
    cached = _tokens.get(key)
    if cached is not None and cached[1] - time.time() > min_lifetime:
        return cached[0]
    token, expires_at = await _mint(repositories)
    _tokens[key] = (token, expires_at)
    return token


async def fresh_token_for(sources: Iterable[PrivateSource]) -> str:
    """A token that reads ``sources`` and nothing else, minted for one Job alone and never cached: a sandbox build's
    (`simulation/build_sandbox.py`), which revokes it (`revoke`) once the build has cloned, so no other Job holds it."""
    token, _expires_at = await _mint(readable(sources))
    return token


async def revoke(token: str) -> bool:
    """Revoke an installation token (`DELETE /installation/token`, authenticated by the token itself); whether GitHub
    says it did (204). Never raises: an unrevoked token still expires within its hour."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    try:
        async with httpx.AsyncClient(base_url=GITHUB_API, timeout=30, transport=transport) as client:
            answer = await client.delete("/installation/token", headers=headers)
    except httpx.HTTPError as e:
        logger.warning("A build's token could not be revoked (it expires within its hour): %s", type(e).__name__)
        return False
    if answer.status_code != 204:
        logger.warning(
            "A build's token was not revoked (it expires within its hour): GitHub said %s", answer.status_code
        )
        return False
    return True


def readable(sources: Iterable[PrivateSource]) -> list[tuple[str, str]]:
    """The repositories of ``sources``, as (organization, name), once this deployment could ask its GitHub App for a
    token that reads them: each is on github.com, all are of one organization, and the deployment has an App. Asks no
    one (GitHub's own answer is `token_for`'s). `SourceCredentialsError` says why not."""
    repositories = sorted({source.repository for source in sources})
    owners = {owner for owner, _ in repositories}
    if len(owners) != 1:
        raise SourceCredentialsError(f"private repositories come from one organization at a time, not {sorted(owners)}")
    if not get_settings().github_app_id:
        raise SourceCredentialsError("this deployment has no GitHub App (GITHUB_APP_ID) to read private repositories")
    return repositories


async def _mint(repositories: list[tuple[str, str]]) -> tuple[str, float]:
    settings = get_settings()
    app = GitHubApp(settings.github_app_id, settings.github_app_key_file)
    names = [name for _, name in repositories]
    try:
        return await app.installation_token(
            repositories[0][0], names, {"contents": "read"}, access="read access", transport=transport
        )
    except GitHubAppError as e:
        raise SourceCredentialsError(str(e)) from e
