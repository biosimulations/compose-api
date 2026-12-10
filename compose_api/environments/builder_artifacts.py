"""Fetching a private build's image from the run that made it (docs/plan-builder-versions.md, step 6): the run's
``image`` artifact, a zip holding the ``docker save`` archive, downloaded with the builder App's installation token
and checked against the size and sha256 the builder reported before anything is kept.

Redirects: GitHub answers the zip download with a redirect to signed blob storage. httpx drops the Authorization header
on a cross-origin redirect, so the token never reaches the storage host.
"""

from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path

import httpx

from compose_api.environments.builder import DISPATCH_API_VERSION
from compose_api.environments.github_app import GITHUB_API

IMAGE_ARTIFACT = "image"
IMAGE_MEMBER = "image.tar"
_CHUNK = 1024 * 1024


class ArtifactError(Exception):
    """The run's image is not there, or is not the image the builder reported; the message says which."""


async def fetch_image(
    repository: str,
    run_id: int,
    token: str,
    dest: Path,
    expected_sha256: str,
    expected_bytes: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Download the run's ``image`` artifact and keep its ``image.tar`` at ``dest`` (mode 0600), only if it is exactly
    ``expected_bytes`` long and hashes to ``expected_sha256``. Raises `ArtifactError` otherwise, and leaves no file."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": DISPATCH_API_VERSION,
    }
    async with httpx.AsyncClient(base_url=GITHUB_API, headers=headers, timeout=60, transport=transport) as client:
        listed = await client.get(
            f"/repos/{repository}/actions/runs/{run_id}/artifacts", params={"name": IMAGE_ARTIFACT, "per_page": 10}
        )
        listed.raise_for_status()
        artifacts = [a for a in listed.json().get("artifacts", []) if a.get("name") == IMAGE_ARTIFACT]
        if len(artifacts) != 1:
            raise ArtifactError(f"run {run_id} has {len(artifacts)} '{IMAGE_ARTIFACT}' artifacts, expected one")
        (artifact,) = artifacts
        if (artifact.get("workflow_run") or {}).get("id") != run_id:
            raise ArtifactError(f"the image artifact is not run {run_id}'s")
        if artifact.get("expired"):
            raise ArtifactError(f"run {run_id}'s image artifact has expired")
        zip_path = dest.parent / (dest.name + ".zip.part")
        async with client.stream(
            "GET", f"/repos/{repository}/actions/artifacts/{artifact['id']}/zip", follow_redirects=True
        ) as answer:
            answer.raise_for_status()
            with zip_path.open("wb") as out:
                async for chunk in answer.aiter_bytes(_CHUNK):
                    out.write(chunk)
    try:
        _extract_checked(zip_path, dest, expected_sha256, expected_bytes, int(artifact.get("size_in_bytes", -1)))
    finally:
        zip_path.unlink(missing_ok=True)


def _extract_checked(zip_path: Path, dest: Path, sha256: str, size: int, zip_size: int) -> None:
    """Write the one member, ``image.tar``, to ``dest`` if it has exactly ``size`` bytes and ``sha256``."""
    if zip_path.stat().st_size != zip_size:
        raise ArtifactError("the downloaded zip is not the size GitHub listed for it")
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        if [m.filename for m in members] != [IMAGE_MEMBER]:
            raise ArtifactError(
                f"the image artifact must hold only {IMAGE_MEMBER}, found {[m.filename for m in members]}"
            )
        partial = dest.parent / (dest.name + ".part")
        digest = hashlib.sha256()
        written = 0
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out, archive.open(IMAGE_MEMBER) as source:
            for chunk in iter(lambda: source.read(_CHUNK), b""):
                written += len(chunk)
                if written > size:  # never write past the size the report declared
                    partial.unlink(missing_ok=True)
                    raise ArtifactError(f"the image is larger than the {size} bytes the build reported")
                digest.update(chunk)
                out.write(chunk)
    if written != size or digest.hexdigest() != sha256:
        partial.unlink(missing_ok=True)
        raise ArtifactError(f"the image does not match the build report: {written} bytes, sha256 {digest.hexdigest()}")
    os.replace(partial, dest)


async def delete_artifact(
    repository: str, artifact_id: int, token: str, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """Delete the run's image artifact once its image is kept, so the archive stops counting against storage."""
    headers = {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": DISPATCH_API_VERSION}
    async with httpx.AsyncClient(base_url=GITHUB_API, headers=headers, timeout=60, transport=transport) as client:
        answer = await client.delete(f"/repos/{repository}/actions/artifacts/{artifact_id}")
        answer.raise_for_status()
