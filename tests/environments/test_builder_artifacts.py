"""The download inside the conversion Job (compose_api/environments/builder_artifacts.py): the reported artifact is
checked against its run, its one member is a regular file named image.tar within the reported size, nothing larger is
written, and the image is kept at 0600 only when its size and sha256 match the build's report."""

import hashlib
import io
import re
import stat
import zipfile
from pathlib import Path

import httpx
import pytest

from compose_api.environments.builder_artifacts import ArtifactError, _copy, delete_artifact, fetch_image

REPO = "vivarium-collective/repo-v2ecoli-builder"
RUN = 987
ARTIFACT = 55
TAR = b"docker archive bytes for the test"
MAX = 10**9
SHA = hashlib.sha256(TAR).hexdigest()


def _zip(members: dict[str, bytes], symlink: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16  # a regular file, as a real archiver writes it
            archive.writestr(info, data)
        if symlink is not None:
            info = zipfile.ZipInfo(symlink)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, b"image.tar")
    return buffer.getvalue()


def _transport(meta: dict[str, object], zipped: bytes, seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}":
            return httpx.Response(200, json=meta)
        if request.url.path.endswith("/zip"):
            return httpx.Response(200, content=zipped)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _meta(zipped: bytes, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": ARTIFACT,
        "name": "image",
        "expired": False,
        "size_in_bytes": len(zipped),
        "workflow_run": {"id": RUN},
    }
    return {**base, **overrides}


async def _fetch(
    tmp_path: Path, zipped: bytes, meta: dict[str, object], nbytes: int = len(TAR), sha: str = SHA
) -> None:
    await fetch_image(
        REPO, RUN, ARTIFACT, "tok", tmp_path / "image.tar", sha, nbytes, MAX,
        transport=_transport(meta, zipped, []),
    )  # fmt: skip


@pytest.mark.asyncio
async def test_the_image_is_kept_at_0600_when_size_and_sha256_match(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    dest = tmp_path / "image.tar"
    await fetch_image(
        REPO, RUN, ARTIFACT, "tok", dest, SHA, len(TAR), MAX, transport=_transport(_meta(zipped), zipped, seen)
    )
    assert dest.read_bytes() == TAR
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["image.tar"]
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen)
    assert seen[0].url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}"  # looked up by its id, not by name


@pytest.mark.asyncio
async def test_a_sha256_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="does not match the build report"):
        await _fetch(tmp_path, zipped, _meta(zipped), sha="0" * 64)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_size_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="does not match the build report"):
        await _fetch(tmp_path, zipped, _meta(zipped), nbytes=len(TAR) + 1)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_artifact_of_another_run_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="is not run"):
        await fetch_image(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.tar", SHA, len(TAR), MAX,
            transport=_transport(_meta(zipped, workflow_run={"id": RUN + 1}), zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_an_artifact_not_named_image_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="is not named 'image'"):
        await _fetch(tmp_path, zipped, _meta(zipped, name="logs"))


@pytest.mark.asyncio
async def test_an_expired_artifact_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="expired before it was taken"):
        await fetch_image(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.tar", SHA, len(TAR), MAX,
            transport=_transport(_meta(zipped, expired=True), zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_an_archive_holding_anything_but_the_image_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR, "extra.txt": b"x"})
    with pytest.raises(ArtifactError, match="exactly one file"):
        await _fetch(tmp_path, zipped, _meta(zipped))


@pytest.mark.asyncio
async def test_a_member_with_another_name_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"other.tar": TAR})
    with pytest.raises(ArtifactError, match=re.escape("only image.tar")):
        await _fetch(tmp_path, zipped, _meta(zipped))


@pytest.mark.asyncio
async def test_a_path_traversal_member_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"../image.tar": TAR})
    with pytest.raises(ArtifactError, match=re.escape("only image.tar")):
        await _fetch(tmp_path, zipped, _meta(zipped))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_symlink_named_image_tar_is_refused(tmp_path: Path) -> None:
    zipped = _zip({}, symlink="image.tar")
    with pytest.raises(ArtifactError, match="symbolic link"):
        await _fetch(tmp_path, zipped, _meta(zipped))


@pytest.mark.asyncio
async def test_a_member_declaring_more_than_the_reported_size_is_refused_before_extracting(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="more than the"):
        await _fetch(tmp_path, zipped, _meta(zipped), nbytes=len(TAR) - 5)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_delete_artifact_asks_github_to_delete_that_artifact() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await delete_artifact(REPO, ARTIFACT, "tok", transport=httpx.MockTransport(handler))
    assert [(r.method, r.url.path) for r in seen] == [("DELETE", f"/repos/{REPO}/actions/artifacts/{ARTIFACT}")]


@pytest.mark.asyncio
async def test_the_download_stops_at_the_size_github_declared(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}":
            return httpx.Response(200, json=_meta(zipped, size_in_bytes=len(zipped) - 10))
        return httpx.Response(200, content=zipped)  # more bytes than the declared size

    with pytest.raises(ArtifactError, match="larger than the"):
        await fetch_image(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.tar", SHA, len(TAR), MAX,
            transport=httpx.MockTransport(handler),
        )  # fmt: skip
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_artifact_over_the_cap_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="cap"):
        await fetch_image(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.tar", SHA, len(TAR), 10,
            transport=_transport(_meta(zipped), zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)


def test_a_member_that_decompresses_past_its_size_is_stopped_at_the_size(tmp_path: Path) -> None:
    import io as _io

    out = _io.BytesIO()
    with pytest.raises(ArtifactError, match="larger than"):
        _copy(_io.BytesIO(b"x" * 100), out, 10, lambda chunk: None)
    assert len(out.getvalue()) <= 10  # nothing past the declared size was written
