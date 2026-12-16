"""A private build's image, fetched from its run's artifact and checked before it is kept
(docs/plan-builder-versions.md, step 6).

Runs INSIDE the conversion Job, never in the API process: the archive is a builder's and may be gigabytes,
so the Job downloads it, checks it, and keeps ``image.tar``; the API only mints and revokes the Job's token
and reads the Job's result.

Entry point: ``python -m compose_api.environments.builder_artifacts``, configured by environment variables
(see `main`). Its token is read from a file (a Secret mounted for that Job alone, group-readable), not the environment.

Redirects: GitHub answers the zip download with a redirect to signed blob storage. httpx drops the Authorization header
on a cross-origin redirect, so the token never reaches the storage host.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

import httpx

from compose_api.environments.builder import DISPATCH_API_VERSION
from compose_api.environments.github_app import GITHUB_API

IMAGE_ARTIFACT = "image"
IMAGE_MEMBER = "image.tar"
_CHUNK = 1024 * 1024
_ZIP_UNIX = 3  # the zip's create_system for a Unix archiver: its external attributes carry the file type


#: what a zip adds around the image.tar it holds (headers, directory); the cap itself is on the image.tar
ZIP_OVERHEAD_BYTES = 1024 * 1024
#: the plain reason a build records when its run's artifact is gone: the artifact keeps only a day
EXPIRED_REASON = "the run's image artifact expired before it was taken; ask for the version again"


class ArtifactError(Exception):
    """The run's image is not there, or is not the image the builder reported; the message says which."""


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": DISPATCH_API_VERSION,
    }


async def fetch_image(
    repository: str,
    run_id: int,
    artifact_id: int,
    token: str,
    dest: Path,
    expected_sha256: str,
    expected_bytes: int,
    max_bytes: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Download the artifact ``artifact_id`` of run ``run_id`` and keep its ``image.tar`` at ``dest`` (mode 0600), only
    if it is exactly ``expected_bytes`` long and hashes to ``expected_sha256``. Refused before any download when either
    size exceeds ``max_bytes``; the download stops at the artifact's declared size. Raises `ArtifactError` otherwise and
    leaves no file behind."""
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
            raise ArtifactError(EXPIRED_REASON)
        zip_size = int(artifact.get("size_in_bytes", -1))
        if zip_size < 0 or zip_size > max_bytes + ZIP_OVERHEAD_BYTES or expected_bytes > max_bytes:
            raise ArtifactError(f"the image is larger than the {max_bytes}-byte cap")
        zip_path = dest.parent / (dest.name + ".zip.part")
        async with client.stream(
            "GET", f"/repos/{repository}/actions/artifacts/{artifact_id}/zip", follow_redirects=True
        ) as answer:
            answer.raise_for_status()
            written = 0
            with zip_path.open("wb") as out:
                async for chunk in answer.aiter_bytes(_CHUNK):
                    written += len(chunk)
                    if written > zip_size:  # the stream stops at the size GitHub declared for the artifact
                        zip_path.unlink(missing_ok=True)
                        raise ArtifactError(f"the download is larger than the {zip_size} bytes GitHub listed")
                    out.write(chunk)
    try:
        _extract_checked(zip_path, dest, expected_sha256, expected_bytes, zip_size)
    finally:
        zip_path.unlink(missing_ok=True)


def _member(archive: zipfile.ZipFile, expected_bytes: int) -> zipfile.ZipInfo:
    """The one member, which must be exactly ``image.tar``, a regular file (no symlink, directory or path), of at most
    ``expected_bytes`` declared bytes: all checked before anything is extracted."""
    members = archive.infolist()
    if len(members) != 1:
        raise ArtifactError(f"the image artifact must hold exactly one file, found {len(members)}")
    (info,) = members
    if info.filename != IMAGE_MEMBER or "/" in info.filename or "\\" in info.filename:
        raise ArtifactError(f"the image artifact must hold only {IMAGE_MEMBER}, found {info.filename!r}")
    if info.is_dir():
        raise ArtifactError(f"{IMAGE_MEMBER} is a directory")
    if info.create_system == _ZIP_UNIX and stat.S_ISLNK(info.external_attr >> 16):
        raise ArtifactError(f"{IMAGE_MEMBER} is a symbolic link")
    if info.create_system == _ZIP_UNIX and not stat.S_ISREG(info.external_attr >> 16):
        raise ArtifactError(f"{IMAGE_MEMBER} is not a regular file")
    if info.file_size > expected_bytes:
        raise ArtifactError(f"{IMAGE_MEMBER} declares {info.file_size} bytes, more than the {expected_bytes} reported")
    return info


def _copy(source: IO[bytes], out: IO[bytes], size: int, update: Callable[[bytes], None]) -> int:
    """Copy ``source`` to ``out`` and return its length, stopping (ArtifactError) before anything past ``size``."""
    written = 0
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        written += len(chunk)
        if written > size:  # never write past the size the report declared
            raise ArtifactError(f"the image is larger than the {size} bytes the build reported")
        update(chunk)
        out.write(chunk)
    return written


def _extract_checked(zip_path: Path, dest: Path, sha256: str, size: int, zip_size: int) -> None:
    """Write the one member to ``dest`` if it is exactly ``size`` bytes and hashes to ``sha256``."""
    if zip_path.stat().st_size != zip_size:
        raise ArtifactError("the downloaded zip is not the size GitHub listed for it")
    partial = dest.parent / (dest.name + ".part")
    digest = hashlib.sha256()
    try:
        with zipfile.ZipFile(zip_path) as archive:
            info = _member(archive, size)
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out, archive.open(info) as source:
                written = _copy(source, out, size, digest.update)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if written != size or digest.hexdigest() != sha256:
        partial.unlink(missing_ok=True)
        raise ArtifactError(f"the image does not match the build report: {written} bytes, sha256 {digest.hexdigest()}")
    os.replace(partial, dest)


async def artifact_metadata(
    repository: str, artifact_id: int, token: str, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """The artifact's metadata (GitHub's record: name, size, expiry, the run that made it). Raises for a missing one."""
    async with httpx.AsyncClient(
        base_url=GITHUB_API, headers=_headers(token), timeout=60, transport=transport
    ) as client:
        answer = await client.get(f"/repos/{repository}/actions/artifacts/{artifact_id}")
        answer.raise_for_status()
        return dict(answer.json())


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


def main() -> int:
    """The Job's entry point. Reads its settings from the environment and its token from the file ``TOKEN_FILE``:
    REPOSITORY, RUN_ID, ARTIFACT_ID, DEST, SHA256, IMAGE_BYTES, MAX_BYTES, TOKEN_FILE. Prints one line on success;
    exits 1 with the reason on stderr otherwise."""
    env = os.environ
    try:
        token = Path(env["TOKEN_FILE"]).read_text().strip()
        asyncio.run(
            fetch_image(
                env["REPOSITORY"],
                int(env["RUN_ID"]),
                int(env["ARTIFACT_ID"]),
                token,
                Path(env["DEST"]),
                env["SHA256"],
                int(env["IMAGE_BYTES"]),
                int(env["MAX_BYTES"]),
            )
        )
    except (ArtifactError, httpx.HTTPError, KeyError, ValueError, OSError) as e:
        print(f"builder artifact: {describe(e)}", file=sys.stderr)
        return 1
    print(f"builder artifact: kept {env['DEST']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
