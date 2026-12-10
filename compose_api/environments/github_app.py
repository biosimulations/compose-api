"""A GitHub App's own requests: its JWT, and an installation token narrowed to the repositories and permissions of one
use (docs.github.com, apps/creating-github-apps/authenticating-with-a-github-app). Two Apps use them, each with only
its own permissions: the one that reads private repositories (`source_credentials`), and the builder repository's,
which starts its workflow (`builder`). Neither the App's key nor a token is ever logged or put in an error message."""

import datetime
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
import jwt

GITHUB_API = "https://api.github.com"
_API_VERSION = "2022-11-28"


class GitHubAppError(Exception):
    """No token could be had: its message names the request and the status, never a header, a key or a token."""


@dataclass(frozen=True)
class GitHubApp:
    """An App, by its id and the file its private key is mounted at."""

    app_id: str
    key_file: str

    def jwt(self) -> str:
        """The App's own credential, for the two requests that mint a token: RS256, ten minutes at most (GitHub's
        limit), issued a minute early for clock drift."""
        try:
            private_key = Path(self.key_file).read_text()
        except OSError as e:
            raise GitHubAppError(f"the GitHub App's key could not be read: {type(e).__name__}") from e
        now = int(time.time())
        try:
            return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, private_key, "RS256")
        except jwt.PyJWTError as e:
            raise GitHubAppError(f"the GitHub App's key is not an RSA private key: {type(e).__name__}") from e

    async def installation_token(
        self,
        owner: str,
        names: Sequence[str],
        permissions: Mapping[str, str],
        *,
        access: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> tuple[str, float]:
        """A token for ``owner``'s repositories ``names`` and nothing else, with ``permissions`` and no others, and when
        it expires (a POSIX time). ``access`` names them in an error: "GitHub gave no <access> to owner/{names}"."""
        headers = {
            "Authorization": f"Bearer {self.jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
        }
        where = f"{owner}/{{{','.join(names)}}}"
        try:
            async with httpx.AsyncClient(
                base_url=GITHUB_API, headers=headers, timeout=30, transport=transport
            ) as client:
                installation = await client.get(f"/repos/{owner}/{names[0]}/installation")
                installation.raise_for_status()
                minted = await client.post(
                    f"/app/installations/{installation.json()['id']}/access_tokens",
                    json={"repositories": list(names), "permissions": dict(permissions)},
                )
                minted.raise_for_status()
                body = minted.json()
            token = str(body["token"])
            expires_at = datetime.datetime.fromisoformat(str(body["expires_at"])).timestamp()
        except httpx.HTTPError as e:  # its message names the request and the status, never a header
            raise GitHubAppError(f"GitHub gave no {access} to {where}: {e}") from e
        except (KeyError, TypeError, ValueError) as e:  # an answer of another shape (never the answer itself)
            raise GitHubAppError(f"GitHub's answer for {where} was not a token") from e
        return token, expires_at
