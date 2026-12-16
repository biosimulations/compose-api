"""The API process's download of a private build's run artifact (compose_api/environments/builder_artifacts.py): the
reported artifact is checked against its run and its listing, nothing larger than the listing is written, and the zip is
kept at 0600 exactly as GitHub sent it. The zip is written, never opened here: its content is the conversion Job's to
check (tests/environments/test_artifact_extract.py)."""

import io
import stat
import traceback
import zipfile
from pathlib import Path

import httpx
import pytest

from compose_api.environments.builder_artifacts import (
    EXPIRED_REASON,
    ZIP_OVERHEAD_BYTES,
    ArtifactError,
    ArtifactExpired,
    delete_artifact,
    describe,
    download_zip,
)

REPO = "vivarium-collective/compose-builder-private"
RUN = 987
ARTIFACT = 55
TAR = b"docker archive bytes for the test"
MAX = 10**9


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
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


async def _download(
    tmp_path: Path, zipped: bytes, meta: dict[str, object], expected: int = len(TAR), cap: int = MAX
) -> int:
    return await download_zip(
        REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", expected, cap, transport=_transport(meta, zipped, [])
    )


@pytest.mark.asyncio
async def test_the_zip_is_kept_at_0600_exactly_as_github_sent_it(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    dest = tmp_path / "image.zip"
    size = await download_zip(
        REPO, RUN, ARTIFACT, "tok", dest, len(TAR), MAX, transport=_transport(_meta(zipped), zipped, seen)
    )
    assert size == len(zipped)
    assert dest.read_bytes() == zipped
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["image.zip"]
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen)
    assert seen[0].url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}"  # looked up by its id, not by name


@pytest.mark.asyncio
async def test_the_zip_is_written_never_opened_here(tmp_path: Path) -> None:
    """Falsified if the API process parsed the archive: bytes that are not a zip at all are kept as sent, and the
    conversion Job's own step is what refuses them (it runs with no token and no network)."""
    junk = b"not a zip file, only bytes"
    assert await _download(tmp_path, junk, _meta(junk)) == len(junk)
    assert (tmp_path / "image.zip").read_bytes() == junk


@pytest.mark.asyncio
async def test_an_artifact_of_another_run_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="is not run"):
        await download_zip(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", len(TAR), MAX,
            transport=_transport(_meta(zipped, workflow_run={"id": RUN + 1}), zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_artifact_not_named_image_is_refused(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="is not named 'image'"):
        await _download(tmp_path, zipped, _meta(zipped, name="logs"))


@pytest.mark.asyncio
async def test_an_expired_artifact_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactExpired) as failure:
        await download_zip(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", len(TAR), MAX,
            transport=_transport(_meta(zipped, expired=True), zipped, seen),
        )  # fmt: skip
    assert str(failure.value) == EXPIRED_REASON
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_the_download_stops_at_the_size_github_listed(tmp_path: Path) -> None:
    """Falsified if more bytes than GitHub listed were written (a lying stream could fill the shared store)."""
    zipped = _zip({"image.tar": TAR})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}":
            return httpx.Response(200, json=_meta(zipped, size_in_bytes=len(zipped) - 10))
        return httpx.Response(200, content=zipped)  # more bytes than the listed size

    with pytest.raises(ArtifactError, match="larger than the"):
        await download_zip(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", len(TAR), MAX, transport=httpx.MockTransport(handler)
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_download_shorter_than_listed_keeps_nothing(tmp_path: Path) -> None:
    """Falsified if a cut-off download were kept: the staged file is the listed size, or it is not there."""
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="GitHub listed"):
        await _download(tmp_path, zipped[:-5], _meta(zipped))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_an_artifact_over_the_cap_is_refused_before_any_download(tmp_path: Path) -> None:
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []
    with pytest.raises(ArtifactError, match="cap"):
        await download_zip(
            REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", len(TAR), 10,
            transport=_transport(_meta(zipped), zipped, seen),
        )  # fmt: skip
    assert not any(r.url.path.endswith("/zip") for r in seen)


@pytest.mark.asyncio
async def test_an_image_over_the_cap_is_refused_even_when_its_zip_is_within_the_overhead(tmp_path: Path) -> None:
    """Falsified if the overhead allowance applied to the image itself (the cap is on image.tar)."""
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(ArtifactError, match="cap"):
        await _download(tmp_path, zipped, _meta(zipped), expected=len(TAR), cap=len(TAR) - 1)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "accepted"), [(ZIP_OVERHEAD_BYTES // 2, True), (2 * ZIP_OVERHEAD_BYTES, False)])
async def test_the_zip_may_exceed_the_cap_by_its_overhead_and_no_more(
    tmp_path: Path, extra: int, accepted: bool
) -> None:
    """Falsified if the zip allowance were zero (a zip half a MiB over the cap, around an image within it, is refused)
    or unbounded (two MiB over is accepted)."""
    cap = len(TAR)
    zipped = b"\0" * extra + _zip({"image.tar": TAR})
    if accepted:
        assert await _download(tmp_path, zipped, _meta(zipped), cap=cap) == len(zipped)
    else:
        with pytest.raises(ArtifactError, match="cap"):
            await _download(tmp_path, zipped, _meta(zipped), cap=cap)
        assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_delete_artifact_asks_github_to_delete_that_artifact() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await delete_artifact(REPO, ARTIFACT, "tok", transport=httpx.MockTransport(handler))
    assert [(r.method, r.url.path) for r in seen] == [("DELETE", f"/repos/{REPO}/actions/artifacts/{ARTIFACT}")]


def _redirect_to_a_signed_blob(zipped: bytes) -> httpx.MockTransport:
    signed = "https://blob.example.net/a.zip?sv=2023&sig=SECRETSIG&se=x"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}":
            return httpx.Response(200, json=_meta(zipped))
        if request.url.host == "blob.example.net":
            return httpx.Response(403, request=request)
        return httpx.Response(302, headers={"Location": signed}, request=request)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_a_refused_redirect_target_keeps_its_signature_out_of_the_line_and_the_reason(tmp_path: Path) -> None:
    """Falsified if the signed blob URL's query (its signature) reached the line `describe` makes: that line is logged
    and shows in the build log."""
    zipped = _zip({"image.tar": TAR})
    with pytest.raises(httpx.HTTPStatusError) as failure:
        await download_zip(
            REPO,
            RUN,
            ARTIFACT,
            "tok",
            tmp_path / "image.zip",
            len(TAR),
            MAX,
            transport=_redirect_to_a_signed_blob(zipped),
        )
    line = describe(failure.value)
    assert "SECRETSIG" not in line and "sig=" not in line
    assert "403" in line and "blob.example.net/a.zip" in line
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_a_refused_redirect_target_raises_an_error_with_no_signature_in_it_or_its_traceback(
    tmp_path: Path,
) -> None:
    """Falsified if the error a refused download raises carried the signed blob URL whole: httpx's own message for a
    failed response names its URL with the query, and the service logs the traceback of what it raises, causes
    included."""
    with pytest.raises(httpx.HTTPStatusError) as failure:
        await download_zip(
            REPO,
            RUN,
            ARTIFACT,
            "tok",
            tmp_path / "image.zip",
            len(TAR),
            MAX,
            transport=_redirect_to_a_signed_blob(_zip({"image.tar": TAR})),
        )
    shown = "".join(traceback.format_exception(failure.value))
    assert "SECRETSIG" not in shown and "sig=" not in shown
    assert "403" in shown and "blob.example.net/a.zip" in shown
    assert failure.value.response.status_code == 403  # still the error callers read the status of


@pytest.mark.asyncio
async def test_the_authorization_header_does_not_follow_the_redirect_to_the_blob_host(tmp_path: Path) -> None:
    """Falsified if the token were sent to the storage host the zip download redirects to."""
    zipped = _zip({"image.tar": TAR})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == f"/repos/{REPO}/actions/artifacts/{ARTIFACT}":
            return httpx.Response(200, json=_meta(zipped))
        if request.url.host == "blob.example.net":
            return httpx.Response(200, content=zipped)
        return httpx.Response(302, headers={"Location": "https://blob.example.net/a.zip?sig=x"}, request=request)

    await download_zip(
        REPO, RUN, ARTIFACT, "tok", tmp_path / "image.zip", len(TAR), MAX, transport=httpx.MockTransport(handler)
    )
    blob = [r for r in seen if r.url.host == "blob.example.net"]
    assert blob and all("authorization" not in r.headers for r in blob)
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen if r.url.host != "blob.example.net")


def test_any_other_transport_error_names_only_its_type() -> None:
    """Falsified if a transport error's message (which can carry a URL with its query) reached the line."""
    error = httpx.ConnectError("connect failed for https://blob.example.net/a.zip?sig=SECRETSIG")
    assert describe(error) == "ConnectError while downloading the artifact"
