"""A private build's image artifact, taken from its run and checked against its listing (docs/plan-builder-versions.md,
step 6).

This runs in the API process, which holds the builder App's token for exactly as long as it takes: the zip is streamed
to a staging folder on the shared store at no more than the size GitHub lists for it (nothing of it is read, only
written), and the token is revoked before the conversion Job is made. The Job, which opens the archive, never holds a
token and has no network (`artifact_extract`).

Redirects: GitHub answers the zip download with a redirect to signed blob storage. httpx drops the Authorization header
on a cross-origin redirect, so the token never reaches the storage host.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx

from compose_api.environments.artifact_extract import ZIP_OVERHEAD_BYTES, ArtifactError
from compose_api.environments.builder import DISPATCH_API_VERSION
from compose_api.environments.github_app import GITHUB_API

__all__ = [
    "EXPIRED_REASON",
    "IMAGE_ARTIFACT",
    "ZIP_OVERHEAD_BYTES",
    "ArtifactError",
    "ArtifactExpired",
    "delete_artifact",
    "describe",
    "download_zip",
]

IMAGE_ARTIFACT = "image"
_CHUNK = 1024 * 1024

#: the plain reason a build records when its run's artifact is gone: the artifact keeps only a day
EXPIRED_REASON = "the run's image artifact expired before it was taken; ask for the version again"


class ArtifactExpired(ArtifactError):
    """The run's artifact has expired: GitHub keeps it for a day."""


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": DISPATCH_API_VERSION,
    }


async def download_zip(
    repository: str,
    run_id: int,
    artifact_id: int,
    token: str,
    dest: Path,
    expected_bytes: int,
    max_bytes: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Download the artifact ``artifact_id`` of run ``run_id`` to ``dest`` (mode 0600) and return its size, only if it
    is named for the image, is that run's, has not expired, and is no larger than GitHub listed for it. Refused before
    any download when the image the build reported (``expected_bytes``) or the zip is over ``max_bytes`` (the zip by the
    overhead a zip adds); the stream stops at the listed size. The zip is written, never read: whether it holds the
    image is for the conversion Job's own step. Raises `ArtifactError` (`ArtifactExpired`) for what is wrong with the
    artifact and `httpx.HTTPError` when GitHub does not answer, and leaves no file behind."""
    async with httpx.AsyncClient(
        base_url=GITHUB_API, headers=_headers(token), timeout=60, transport=transport
    ) as client:
        meta = await client.get(f"/repos/{repository}/actions/artifacts/{artifact_id}")
        meta.raise_for_status()
        artifact = meta.json()
        if artifact.get("name") != IMAGE_ARTIFACT:
            raise ArtifactError(f"artifact {artifact_id} is not named '{IMAGE_ARTIFACT}'")
        if (artifact.get("workflow_run") or {}).get("id") != run_id:
            raise ArtifactError(f"artifact {artifact_id} is not run {run_id}'s")
        if artifact.get("expired"):
            raise ArtifactExpired(EXPIRED_REASON)
        zip_size = int(artifact.get("size_in_bytes", -1))
        if zip_size < 0 or zip_size > max_bytes + ZIP_OVERHEAD_BYTES or expected_bytes > max_bytes:
            raise ArtifactError(f"the image is larger than the {max_bytes}-byte cap")
        partial = dest.parent / (dest.name + ".part")
        kept = False
        try:
            async with client.stream(
                "GET", f"/repos/{repository}/actions/artifacts/{artifact_id}/zip", follow_redirects=True
            ) as answer:
                try:
                    answer.raise_for_status()
                except httpx.HTTPStatusError as e:
                    # the blob's URL, which httpx's own message carries whole, ends in a signature: no traceback may
                    raise httpx.HTTPStatusError(describe(e), request=e.request, response=e.response) from None
                written = 0
                fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as out:
                    async for chunk in answer.aiter_bytes(_CHUNK):
                        written += len(chunk)
                        if written > zip_size:  # the stream stops at the size GitHub listed for the artifact
                            raise ArtifactError(f"the download is larger than the {zip_size} bytes GitHub listed")
                        await asyncio.to_thread(out.write, chunk)  # the shared store can be slow: not on the event loop
            if written != zip_size:
                raise ArtifactError(f"the download is {written} bytes, not the {zip_size} GitHub listed")
            os.replace(partial, dest)
            kept = True
        finally:
            if not kept:
                partial.unlink(missing_ok=True)
    return zip_size


async def delete_artifact(
    repository: str, artifact_id: int, token: str, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """Delete the run's image artifact once its image is kept, so the archive stops counting against storage."""
    async with httpx.AsyncClient(
        base_url=GITHUB_API, headers=_headers(token), timeout=60, transport=transport
    ) as client:
        answer = await client.delete(f"/repos/{repository}/actions/artifacts/{artifact_id}")
        answer.raise_for_status()


def describe(error: Exception) -> str:
    """A failure as a line that is safe to keep: a GitHub or blob response names its status and its URL without the
    query (the blob URL's query is a signature, and httpx's own message would carry it); any other transport error
    names only its type."""
    if isinstance(error, httpx.HTTPStatusError):
        return (
            f"{error.response.status_code} {error.response.reason_phrase} for {error.request.url.copy_with(query=None)}"
        )
    if isinstance(error, httpx.HTTPError):
        return f"{type(error).__name__} while downloading the artifact"
    return str(error)
