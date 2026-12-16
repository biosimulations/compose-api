"""The conversion Job's own steps (compose_api/environments/artifact_extract.py), run as the Job runs them.

``fence``: real sockets decide it. The step fails when the pod can open a connection to the cluster's API server or to
a public address, and passes only when neither answers, so a cluster that does not enforce the pod's NetworkPolicy never
gets as far as the untrusted archive.

``extract``: the staged zip's one member is a regular file named image.tar within the reported size, nothing larger is
written, and the image is kept at 0600 only when its size and sha256 match the build's report.
"""

import contextlib
import hashlib
import io
import re
import socket
import stat
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from compose_api.environments import artifact_extract
from compose_api.environments.artifact_extract import (
    LINE_PREFIX,
    STAGED_ZIP,
    ZIP_OVERHEAD_BYTES,
    ArtifactError,
    _copy,
    extract,
    fence,
    fence_targets,
    main,
    reachable,
)

TAR = b"docker archive bytes for the test"
MAX = 10**9
SHA = hashlib.sha256(TAR).hexdigest()


# --- the fence -------------------------------------------------------------------------------------------------------


@contextlib.contextmanager
def _listening() -> Iterator[tuple[str, int]]:
    """An address that accepts TCP connections: a local server's."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    try:
        yield "127.0.0.1", server.getsockname()[1]
    finally:
        server.close()


def _closed() -> tuple[str, int]:
    """An address that refuses TCP connections: a local port nothing listens on."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    port = server.getsockname()[1]
    server.close()
    return "127.0.0.1", port


def _pod_env(api: tuple[str, int]) -> dict[str, str]:
    """What a pod's environment holds of the cluster's API server."""
    return {"KUBERNETES_SERVICE_HOST": api[0], "KUBERNETES_SERVICE_PORT": str(api[1])}


def test_the_fence_fails_the_job_when_the_pod_can_reach_the_api_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a pod that can connect to the cluster's API server passed: without a policy every pod can, and this
    is the check that the policy is in force."""
    monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", _closed())
    with _listening() as api, pytest.raises(ArtifactError, match=re.escape(f"{api[0]}:{api[1]}")):
        fence(_pod_env(api), timeout=1)


def test_the_fence_fails_the_job_when_the_pod_can_reach_a_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if reaching only the public address passed: a policy that let the internet through is no policy."""
    with _listening() as public:
        monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", public)
        with pytest.raises(ArtifactError, match=re.escape(f"{public[0]}:{public[1]}")):
            fence(_pod_env(_closed()), timeout=1)


def test_the_fence_names_every_address_that_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    with _listening() as api, _listening() as public:
        monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", public)
        with pytest.raises(ArtifactError) as failure:
            fence(_pod_env(api), timeout=1)
    assert f"{api[0]}:{api[1]}" in str(failure.value) and f"{public[0]}:{public[1]}" in str(failure.value)


def test_the_fence_passes_only_when_nothing_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a pod with no network failed its own fence (then no conversion would ever run)."""
    monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", _closed())
    fence(_pod_env(_closed()), timeout=1)


@pytest.mark.parametrize(
    "env",
    [{}, {"KUBERNETES_SERVICE_HOST": "10.43.0.1"}, _pod_env(("10.43.0.1", 443)) | {"KUBERNETES_SERVICE_PORT": "x"}],
)
def test_the_fence_refuses_when_it_cannot_tell_where_the_api_server_is(env: dict[str, str]) -> None:
    """Falsified if a check that could not be made passed: the pod is given the API server's address by Kubernetes, and
    a pod without it is not one the fence can vouch for."""
    with pytest.raises(ArtifactError, match="network cannot be checked"):
        fence_targets(env)


def test_the_fence_tries_the_api_server_the_pod_is_given_and_a_public_address() -> None:
    assert fence_targets(_pod_env(("10.43.0.1", 443))) == [("10.43.0.1", 443), artifact_extract.EXTERNAL_TARGET]


def test_a_dropped_connection_counts_as_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a connection a policy drops (it times out, it is not refused) were read as reachable or crashed the
    fence: both a refusal and a timeout are the answer wanted."""

    def dropped(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", dropped)
    assert reachable([("10.43.0.1", 443), ("1.1.1.1", 443)], timeout=0.1) == []


def test_the_fence_entry_point_exits_1_with_one_prefixed_line_when_the_pod_has_a_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", _closed())
    with _listening() as api:
        assert main(["fence"], _pod_env(api)) == 1
    out = capsys.readouterr()
    assert out.err.startswith(LINE_PREFIX) and "network policy" in out.err and len(out.err.splitlines()) == 1


def test_the_fence_entry_point_exits_0_for_a_pod_with_no_network_without_a_failure_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Falsified if the success line carried the failure prefix: the service reads prefixed lines back as the reason a
    later step failed, and would report a success as the reason."""
    monkeypatch.setattr(artifact_extract, "EXTERNAL_TARGET", _closed())
    assert main(["fence"], _pod_env(_closed())) == 0
    out = capsys.readouterr()
    assert out.out.strip() and LINE_PREFIX not in out.out and out.err == ""


# --- the extract -----------------------------------------------------------------------------------------------------


def _zip(members: dict[str, bytes], symlink: str | None = None, encrypted: bool = False) -> bytes:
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
    raw = bytearray(buffer.getvalue())
    if encrypted:
        # the general purpose flag's encryption bit, in the central directory's entry (zipfile resets its own)
        raw[raw.index(b"PK\x01\x02") + 8] |= 0x1
    return bytes(raw)


def _staged(tmp_path: Path, zipped: bytes) -> tuple[Path, Path]:
    """The staged zip (read-only to the Job, in its own folder) and the scratch folder the image goes to."""
    staging, scratch = tmp_path / "staging", tmp_path / "scratch"
    staging.mkdir()
    scratch.mkdir()
    (staging / STAGED_ZIP).write_bytes(zipped)
    return staging / STAGED_ZIP, scratch


def _extract(tmp_path: Path, zipped: bytes, size: int = len(TAR), sha: str = SHA, max_bytes: int = MAX) -> Path:
    staged, scratch = _staged(tmp_path, zipped)
    extract(staged, scratch / "image.tar", sha, size, max_bytes)
    return scratch


def test_the_image_is_kept_at_0600_when_size_and_sha256_match(tmp_path: Path) -> None:
    scratch = _extract(tmp_path, _zip({"image.tar": TAR}))
    assert (scratch / "image.tar").read_bytes() == TAR
    assert stat.S_IMODE((scratch / "image.tar").stat().st_mode) == 0o600
    assert sorted(p.name for p in scratch.iterdir()) == ["image.tar"]


def test_a_sha256_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    """Falsified if an image other than the one the trusted publish job measured were kept (the artifact could have been
    replaced between the measuring and the download)."""
    with pytest.raises(ArtifactError, match="does not match the build report"):
        _extract(tmp_path, _zip({"image.tar": TAR}), sha="0" * 64)
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_size_that_does_not_match_the_report_keeps_nothing(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="does not match the build report"):
        _extract(tmp_path, _zip({"image.tar": TAR}), size=len(TAR) + 1)
    assert list((tmp_path / "scratch").iterdir()) == []


def test_an_archive_holding_anything_but_the_image_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="exactly one file"):
        _extract(tmp_path, _zip({"image.tar": TAR, "extra.txt": b"x"}))


def test_a_member_with_another_name_is_refused_and_its_name_is_not_repeated(tmp_path: Path) -> None:
    """Falsified if the untrusted archive's own file name reached the reason: the line is read back from the step's log
    as the version's reason, and a name can be as long and as strange as its author likes."""
    with pytest.raises(ArtifactError, match=re.escape("only image.tar")) as refused:
        _extract(tmp_path, _zip({"other-SENTINEL.tar": TAR}))
    assert "SENTINEL" not in str(refused.value)


def test_a_path_traversal_member_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match=re.escape("only image.tar")):
        _extract(tmp_path, _zip({"../image.tar": TAR}))
    assert list((tmp_path / "scratch").iterdir()) == []
    assert not (tmp_path / "image.tar").exists()


def test_a_symlink_named_image_tar_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="symbolic link"):
        _extract(tmp_path, _zip({}, symlink="image.tar"))


def test_a_member_whose_archiver_left_its_file_type_unset_is_a_plain_file(tmp_path: Path) -> None:
    """Falsified if a legitimate artifact were refused for an archiver that records no file type (zipfile's own
    `writestr` by name is one): the member is only ever read, never materialised from its attributes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("image.tar", TAR)
    assert (_extract(tmp_path, buffer.getvalue()) / "image.tar").read_bytes() == TAR


def test_a_member_of_any_other_explicit_type_is_refused(tmp_path: Path) -> None:
    """Falsified if only a symlink were refused: a named pipe or a device is as little an image."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("image.tar")
        info.create_system = 3
        info.external_attr = (stat.S_IFIFO | 0o644) << 16
        archive.writestr(info, TAR)
    with pytest.raises(ArtifactError, match="not a regular file"):
        _extract(tmp_path, buffer.getvalue())


def _zip_compressed(method: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=method) as archive:
        archive.writestr("image.tar", TAR)
    return buffer.getvalue()


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_member_compressed_in_a_way_the_standard_library_expands_without_a_bound_is_refused(
    tmp_path: Path, method: int
) -> None:
    """Falsified if a bzip2 or lzma member were read: the standard library expands a read of either with no bound on
    what one read holds in memory (measured: 324 bytes of such a zip took 256 MiB), so a hostile zip could take the
    memory of the Job's pod before the size checks, which count what was already written, could stop it. Only the
    compressions whose reads are bounded are read."""
    with pytest.raises(ArtifactError, match="compressed in a way"):
        _extract(tmp_path, _zip_compressed(method))
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_a_stored_or_deflated_member_is_read_as_the_artifact_zip_GitHub_makes_is(tmp_path: Path, method: int) -> None:
    """Falsified if the allowed compressions refused what GitHub makes (a deflated zip, stored at compression level 0):
    every private build would then fail at the extract."""
    assert (_extract(tmp_path, _zip_compressed(method)) / "image.tar").read_bytes() == TAR


def test_an_encrypted_member_is_refused_before_it_is_read(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="encrypted"):
        _extract(tmp_path, _zip({"image.tar": TAR}, encrypted=True))
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_member_declaring_more_than_the_reported_size_is_refused_before_extracting(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="more than the"):
        _extract(tmp_path, _zip({"image.tar": TAR}), size=len(TAR) - 5)
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_member_that_decompresses_past_its_size_is_stopped_at_the_size() -> None:
    """Falsified if a member whose header understates its size could write past the reported size: the copy counts the
    bytes it really writes."""
    out = io.BytesIO()
    with pytest.raises(ArtifactError, match="larger than"):
        _copy(io.BytesIO(b"x" * 100), out, 10, lambda chunk: None)
    assert len(out.getvalue()) <= 10


def test_an_image_over_the_cap_is_refused_before_the_zip_is_opened(tmp_path: Path) -> None:
    """Falsified if the cap were checked only on the download: the Job holds it too, whatever the API staged."""
    with pytest.raises(ArtifactError, match="cap"):
        _extract(tmp_path, _zip({"image.tar": TAR}), max_bytes=len(TAR) - 1)


@pytest.mark.parametrize(("extra", "accepted"), [(ZIP_OVERHEAD_BYTES // 2, True), (2 * ZIP_OVERHEAD_BYTES, False)])
def test_the_zip_may_exceed_the_cap_by_its_overhead_and_no_more(tmp_path: Path, extra: int, accepted: bool) -> None:
    """Falsified if the zip allowance were zero (a zip half a MiB over the cap, around an image within it, is refused)
    or unbounded (two MiB over is accepted). The image itself is held to the cap."""
    zipped = b"\0" * extra + _zip({"image.tar": TAR})  # leading bytes are read as the archive's own offset
    if accepted:
        assert (_extract(tmp_path, zipped, max_bytes=len(TAR)) / "image.tar").read_bytes() == TAR
    else:
        with pytest.raises(ArtifactError, match=r"larger than the \d+-byte cap allows"):
            _extract(tmp_path, zipped, max_bytes=len(TAR))


def test_a_staged_download_that_is_a_symlink_is_refused(tmp_path: Path) -> None:
    """Falsified if a link at the staged path were followed: whatever it points at would be read as the artifact."""
    real = tmp_path / "elsewhere.zip"
    real.write_bytes(_zip({"image.tar": TAR}))
    staging, scratch = tmp_path / "staging", tmp_path / "scratch"
    staging.mkdir()
    scratch.mkdir()
    (staging / STAGED_ZIP).symlink_to(real)
    with pytest.raises(ArtifactError, match="not a regular file"):
        extract(staging / STAGED_ZIP, scratch / "image.tar", SHA, len(TAR), MAX)


def test_a_file_that_is_not_a_zip_is_one_reason_not_a_traceback(tmp_path: Path) -> None:
    """Falsified if a corrupt archive escaped as an unhandled error: the step's one line is the version's reason."""
    with pytest.raises(ArtifactError, match="cannot be read as a zip file"):
        _extract(tmp_path, b"this is not a zip file at all")
    assert list((tmp_path / "scratch").iterdir()) == []


def test_a_member_whose_data_is_damaged_keeps_nothing(tmp_path: Path) -> None:
    """Falsified if bytes that fail the zip's own CRC were left behind as an image."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("image.tar", TAR)
    damaged = bytearray(buffer.getvalue())
    damaged[damaged.index(TAR) + 3] ^= 0xFF  # a flipped bit in the stored data
    with pytest.raises(ArtifactError, match=r"cannot be read as a zip file|does not match the build report"):
        _extract(tmp_path, bytes(damaged))
    assert list((tmp_path / "scratch").iterdir()) == []


def _env(tmp_path: Path, staged: Path, **overrides: str) -> dict[str, str]:
    base = {
        "ZIP": str(staged),
        "DEST": str(tmp_path / "scratch" / "image.tar"),
        "SHA256": SHA,
        "IMAGE_BYTES": str(len(TAR)),
        "MAX_BYTES": str(MAX),
    }
    return {**base, **overrides}


def test_the_extract_entry_point_reads_its_settings_from_the_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staged, scratch = _staged(tmp_path, _zip({"image.tar": TAR}))
    assert main(["extract"], _env(tmp_path, staged)) == 0
    assert (scratch / "image.tar").read_bytes() == TAR
    assert LINE_PREFIX not in capsys.readouterr().out


def test_the_extract_entry_point_prints_one_prefixed_line_for_a_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Falsified if the reason were a traceback: the line the Job writes is what becomes the version's reason."""
    staged, _ = _staged(tmp_path, _zip({"image.tar": TAR}))
    assert main(["extract"], _env(tmp_path, staged, SHA256="0" * 64)) == 1
    err = capsys.readouterr().err
    assert err.startswith(LINE_PREFIX) and "does not match the build report" in err and len(err.splitlines()) == 1


def test_a_missing_setting_names_itself_and_is_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staged, _ = _staged(tmp_path, _zip({"image.tar": TAR}))
    env = _env(tmp_path, staged)
    del env["SHA256"]
    assert main(["extract"], env) == 1
    assert capsys.readouterr().err == f"{LINE_PREFIX}the step's setting SHA256 is missing\n"


@pytest.mark.parametrize("argv", [[], ["unpack"], ["fence", "extract"]])
def test_an_unknown_step_is_a_usage_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv, {}) == 2
    assert "usage:" in capsys.readouterr().err
