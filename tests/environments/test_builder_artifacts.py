"""Fetching a private build's image (compose_api/environments/builder_artifacts.py): the run's ``image`` artifact is
kept only when it is exactly the size and hash the build reported, as a 0600 file, with no other file left behind."""

import hashlib
import io
import re
import stat
import zipfile
from pathlib import Path

import httpx
import pytest

from compose_api.environments.builder_artifacts import ArtifactError, delete_artifact, fetch_image

REPO = "vivarium-collective/repo-v2ecoli-builder"
RUN = 987
TAR = b"docker archive bytes for the test"
SHA = hashlib.sha256(TAR).hexdigest()


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _transport(artifacts: list[dict[str, object]], zipped: bytes, seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == f"/repos/{REPO}/actions/runs/{RUN}/artifacts":
            return httpx.Response(200, json={"artifacts": artifacts})
        if request.url.path.endswith("/zip"):
            return httpx.Response(200, content=zipped)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _artifact(zipped: bytes, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": 55,
        "name": "image",
        "expired": False,
        "size_in_bytes": len(zipped),
        "workflow_run": {"id": RUN},
    }
    return {**base, **overrides}


@pytest.mark.asyncio
async def test_the_image_is_kept_at_0600_when_size_and_sha256_match(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    dest = tmp_path / "image.tar"
    await fetch_image(REPO, RUN, "tok", dest, SHA, len(TAR), transport=_transport([_artifact(zipped)], zipped, seen))
    assert dest.read_bytes() == TAR
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["image.tar"]
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen)
    assert seen[0].url.params.get("name") == "image"


@pytest.mark.asyncio
async def test_a_sha256_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    dest = tmp_path / "image.tar"
    with pytest.raises(ArtifactError, match="does not match the build report"):
        await fetch_image(
            REPO, RUN, "tok", dest, "0" * 64, len(TAR), transport=_transport([_artifact(zipped)], zipped, [])
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_size_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    dest = tmp_path / "image.tar"
    with pytest.raises(ArtifactError, match="does not match the build report"):
        await fetch_image(
            REPO, RUN, "tok", dest, SHA, len(TAR) + 1, transport=_transport([_artifact(zipped)], zipped, [])
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_expired_artifact_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="expired"):
        await fetch_image(
            REPO, RUN, "tok", tmp_path / "image.tar", SHA, len(TAR),
            transport=_transport([_artifact(zipped, expired=True)], zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_a_run_without_exactly_one_image_artifact_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="expected one"):
        await fetch_image(REPO, RUN, "tok", tmp_path / "image.tar", SHA, len(TAR), transport=_transport([], zipped, []))


@pytest.mark.asyncio
async def test_an_archive_holding_anything_but_the_image_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR, "extra.txt": b"x"})
    with pytest.raises(ArtifactError, match=re.escape("must hold only image.tar")):
        await fetch_image(
            REPO, RUN, "tok", tmp_path / "image.tar", SHA, len(TAR),
            transport=_transport([_artifact(zipped)], zipped, []),
        )  # fmt: skip


@pytest.mark.asyncio
async def test_a_zip_path_traversal_member_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"../image.tar": TAR})
    with pytest.raises(ArtifactError, match=re.escape("must hold only image.tar")):
        await fetch_image(
            REPO, RUN, "tok", tmp_path / "image.tar", SHA, len(TAR),
            transport=_transport([_artifact(zipped)], zipped, []),
        )  # fmt: skip
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_artifact_of_another_run_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    other = _artifact(zipped, workflow_run={"id": RUN + 1})
    with pytest.raises(ArtifactError, match="is not run"):
        await fetch_image(
            REPO, RUN, "tok", tmp_path / "image.tar", SHA, len(TAR), transport=_transport([other], zipped, seen)
        )
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_an_image_larger_than_the_declared_size_is_stopped_while_streaming(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    dest = tmp_path / "image.tar"
    with pytest.raises(ArtifactError, match="larger than"):
        await fetch_image(
            REPO, RUN, "tok", dest, SHA, len(TAR) - 5, transport=_transport([_artifact(zipped)], zipped, [])
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_delete_artifact_asks_github_to_delete_that_artifact() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await delete_artifact(REPO, 55, "tok", transport=httpx.MockTransport(handler))
    assert [(r.method, r.url.path) for r in seen] == [("DELETE", f"/repos/{REPO}/actions/artifacts/55")]
