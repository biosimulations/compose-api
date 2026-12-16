"""Where a private build's image comes from (docs/plan-builder-versions.md, step 6). The builder record's artifact
decides the conversion path; a docker-archive without one is never pulled or built; a consumed artifact cannot be made
again; an expired one says so. The API stages the artifact's zip and revokes its read token BEFORE the conversion Job
exists, the staged folder never outlives the conversion's Job, and the artifact is released only once its SIF is on the
store. Tokens are the builder App's, revoked in order."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from pydantic import ValidationError

from compose_api.config import BuilderRoleRepository, Settings, override_settings
from compose_api.environments import artifact_conversion as conversion
from compose_api.environments import lifecycle
from compose_api.environments.artifact_extract import LINE_PREFIX, STAGED_ZIP
from compose_api.environments.builder_artifacts import EXPIRED_REASON, ArtifactError, ArtifactExpired
from compose_api.simulation import handlers
from compose_api.simulation.build_k8s import conversion_name
from compose_api.simulation.builds import BuildFailedError
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr
from compose_api.simulation.hpc_utils import get_builder_artifact_staging_dir, get_builder_artifact_staging_root
from compose_api.simulation.prebuilt import artifact_definition, is_archive_definition, prebuilt_definition
from tests.fixtures.builder_fixtures import ROLE_ENTRY, WHOLE

SHA = "ab" * 32
RECORD: dict[str, Any] = {
    "run_id": 987,
    "repository": "vivarium-collective/compose-builder-v2ecoli",
    "repository_id": "905123",
    "image_artifact_id": 55,
    "image_sha256": SHA,
    "image_bytes": 1000,
}
SETTINGS = {
    "build_k8s_artifact_image": "ghcr.io/biosimulations/compose-api:0.7.130",
    "build_k8s_accounts_configmap": "acc",
}


class _Present:
    """The cluster, as these tests need it: the passwd ConfigMap is deployed, and no step log (a test overrides)."""

    def accounts_present(self, _name: str) -> bool:
        return True

    def container_log(self, _name: str, _container: str) -> str:
        return ""


class _NoRun:
    """The run records: none unfinished for the simulator (a test overrides it to have one)."""

    async def get_hpcrun_by_ref(self, **_kwargs: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The cluster, and a store under the test's own folder: no staging folder is made anywhere else."""
    monkeypatch.setattr(conversion, "k8s_builds", lambda: _Present())
    with override_settings(simulation_store_base_path=str(tmp_path / "store")):
        yield


def _version(definition: ContainerizationFileRepr) -> Any:
    return SimpleNamespace(
        database_id=7,
        container_def=definition,
        container_def_hash=f"hash-of-{definition.representation[:24]}",
        label="v",
    )


async def _convert(record: dict[str, Any], hpc: Any = None) -> Any:
    return await conversion.convert(_version(artifact_definition(SHA)), 3, record, cast(Any, hpc or _NoRun()), "s")


class _Environments:
    def __init__(self, record: dict[str, Any] | None) -> None:
        self.record = record
        self.consumed: list[int] = []

    async def builder_artifact_of(self, _hash: str) -> tuple[int, dict[str, Any]] | None:
        return None if self.record is None else (3, self.record)

    async def consume_artifact(self, version_id: int) -> None:
        self.consumed.append(version_id)


class _Images:
    """The simulator database the record of a SIF goes to: it records the image, and its location is the store's."""

    async def record_image(self, *_args: Any, **_kwargs: Any) -> object:
        return object()


class _Slurm:
    def __init__(self) -> None:
        self.downloads: list[Any] = []

    async def download_container(self, image: Any) -> None:
        self.downloads.append(image)


def _patch_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_ready(*_args: Any) -> bool:
        return False

    monkeypatch.setattr(handlers, "_image_ready", not_ready)


async def _dispatch(version: Any, environments: _Environments, slurm: _Slurm) -> None:
    await handlers._download_or_build_container(
        cast(Any, slurm),
        version,
        cast(Any, _NoRun()),
        cast(Any, object()),
        "suffix",
        cast(Any, _Images()),
        cast(Any, environments),
    )


def _order_of(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    """Record the token, download, Job, delete and release steps in the order they happen (tokens by access). The
    download writes a zip where it is told, and the Job's creation records whether the staged folder exists then."""

    async def mint(repository: str, permissions: dict[str, str]) -> str:
        access = next(iter(permissions))
        order.append(f"mint-{access}")
        return f"{access}-token"

    async def revoke(token: str) -> bool:
        order.append(f"revoke-{token.split('-')[0]}")
        return True

    async def download(*args: Any, **_kwargs: Any) -> int:
        order.append("download")
        dest = cast(Path, args[4])
        dest.write_bytes(b"zip")
        return 3

    async def submit(_version: Any, _record: Any, staging: Path, *_args: Any) -> Any:
        order.append("submit")
        assert (staging / STAGED_ZIP).read_bytes() == b"zip", "the Job is made once its zip is staged"
        return SimpleNamespace(database_id=11, external_id="convert-x")

    async def wait(run: Any, _hpc: Any) -> Any:
        order.append("wait")
        return run

    async def delete(repository: str, artifact_id: int, token: str, transport: Any = None) -> None:
        order.append(f"delete-{token.split('-')[0]}")

    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    monkeypatch.setattr(conversion, "download_zip", download)
    monkeypatch.setattr(conversion, "submit_artifact", submit)
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    monkeypatch.setattr(conversion, "delete_artifact", delete)


def _staging_of(version: Any = None) -> Path:
    return get_builder_artifact_staging_dir(conversion_name(version or _version(artifact_definition(SHA)), "s"))


@pytest.mark.asyncio
async def test_a_version_with_an_artifact_record_is_converted_and_never_pulled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a version holding an artifact reached the pull path: its download is never asked for."""
    _patch_ready(monkeypatch)
    converted: list[Any] = []

    async def convert(version: Any, version_id: int, record: dict[str, Any], *_args: Any) -> Any:
        converted.append((version_id, record["image_sha256"]))
        return SimpleNamespace(database_id=11)

    released: list[tuple[Any, ...]] = []

    async def release(*args: Any, **_kwargs: Any) -> None:
        released.append(args)

    monkeypatch.setattr(conversion, "convert", convert)
    monkeypatch.setattr(conversion, "release", release)
    slurm = _Slurm()
    with override_settings(**SETTINGS):
        await _dispatch(_version(artifact_definition(SHA)), _Environments(RECORD), slurm)
    assert converted == [(3, SHA)]
    assert slurm.downloads == []
    assert [args[:3] for args in released] == [(RECORD["repository"], 55, 3)], "released once its SIF is recorded"


@pytest.mark.asyncio
async def test_a_docker_archive_without_a_record_is_refused_and_never_pulled_or_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a docker-archive definition were pulled or built from its text when no build record holds its
    artifact (for example, after its record was lost): the version fails with the reason, and nothing runs."""
    _patch_ready(monkeypatch)
    slurm = _Slurm()
    with pytest.raises(conversion.ImageUnavailable, match="cannot be made"):
        await _dispatch(_version(artifact_definition(SHA)), _Environments(None), slurm)
    assert slurm.downloads == []


@pytest.mark.asyncio
async def test_a_consumed_artifact_is_never_converted_again() -> None:
    """Falsified if a lost SIF of an already-converted image were made again from an artifact that is deleted: the
    conversion refuses with the reason before any token is minted or any request is made."""
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match="cannot be made again"):
        await _convert({**RECORD, "consumed": True})


@pytest.mark.asyncio
async def test_an_expired_artifact_fails_with_the_plain_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if an expired artifact were reported as anything but expiry: the version says the artifact expired
    before it was taken, and asks for the version again."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def expired(*_args: Any, **_kwargs: Any) -> int:
        order.append("download")
        raise ArtifactExpired(EXPIRED_REASON)

    monkeypatch.setattr(conversion, "download_zip", expired)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    assert str(failure.value) == EXPIRED_REASON
    assert order == ["mint-actions", "download", "revoke-actions"], "the read token is revoked; no Job is made"
    assert not _staging_of().exists()


@pytest.mark.asyncio
async def test_the_read_token_is_revoked_before_the_conversion_job_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a token were alive while the Job that opens the untrusted archive runs: the zip is downloaded and
    the token revoked first, the Job made after, and nothing is deleted from GitHub (that waits for `release`)."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    with override_settings(**SETTINGS):
        await _convert(RECORD)
    assert order == ["mint-actions", "download", "revoke-actions", "submit", "wait"]


@pytest.mark.asyncio
async def test_the_staged_zip_is_removed_whether_the_conversion_succeeds_or_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a gigabyte archive stayed on the shared store after its conversion, in either outcome."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    with override_settings(**SETTINGS):
        await _convert(RECORD)
    assert not _staging_of().exists()

    async def wait(run: Any, _hpc: Any) -> Any:
        raise BuildFailedError("the Job failed")

    monkeypatch.setattr(conversion, "wait_for_build", wait)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable):
        await _convert(RECORD)
    assert not _staging_of().exists()


@pytest.mark.asyncio
async def test_a_cancelled_conversion_leaves_the_staged_zip_to_the_sweep_for_its_job_may_still_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the staged zip were removed while the Job that reads it may still be running (a restart or a
    cancelled request does not end the Job, and whoever asks next joins its run): it stays, and `sweep_staging` removes
    it once no Job can be reading it."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def cancelled(*_args: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(conversion, "wait_for_build", cancelled)
    with override_settings(**SETTINGS), pytest.raises(asyncio.CancelledError):
        await _convert(RECORD)
    assert (_staging_of() / STAGED_ZIP).read_bytes() == b"zip"
    _age(_staging_of(), 7200 + 3600 + 60)
    assert conversion.sweep_staging(7200 + 3600) == [_staging_of().name]


@pytest.mark.asyncio
async def test_a_job_that_cannot_be_made_still_removes_the_staged_zip(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def refused(*_args: Any) -> Any:
        raise RuntimeError("the cluster refused the Job")

    monkeypatch.setattr(conversion, "submit_artifact", refused)
    with override_settings(**SETTINGS), pytest.raises(RuntimeError, match="refused the Job"):
        await _convert(RECORD)
    assert not _staging_of().exists()
    assert order == ["mint-actions", "download", "revoke-actions"]


@pytest.mark.asyncio
async def test_the_staged_folder_is_owner_only_and_named_for_its_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if another user of the shared store could read the staged folder (the zip's own mode is the download's:
    tests/environments/test_builder_artifacts.py), or if the Job could not be told its folder by its own name."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    seen: list[Path] = []

    async def submit(_version: Any, _record: Any, staging: Path, *_args: Any) -> Any:
        seen.append(staging)
        assert oct(staging.stat().st_mode & 0o777) == "0o700"
        return SimpleNamespace(database_id=11, external_id="convert-x")

    monkeypatch.setattr(conversion, "submit_artifact", submit)
    with override_settings(**SETTINGS):
        await _convert(RECORD)
    assert seen == [_staging_of()]
    assert seen[0].parent == get_builder_artifact_staging_root()


@pytest.mark.asyncio
async def test_release_deletes_with_a_write_token_then_marks_consumed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the artifact were marked consumed before it is gone, or the write token outlived its delete."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Environments(_Environments):
        async def consume_artifact(self, version_id: int) -> None:
            order.append("consume")

    with override_settings(**SETTINGS):
        await conversion.release(RECORD["repository"], 55, 3, cast(Any, Environments(RECORD)))
    assert order == ["mint-actions", "delete-actions", "revoke-actions", "consume"]


@pytest.mark.asyncio
async def test_a_failed_delete_leaves_the_version_unmarked_and_the_image_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a failed delete marked the artifact consumed (its SIF could then never be made again) or the write
    token were kept."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise httpx.HTTPError("GitHub refused the delete")

    monkeypatch.setattr(conversion, "delete_artifact", refuse)

    class Environments(_Environments):
        async def consume_artifact(self, version_id: int) -> None:
            order.append("consume")

    await conversion.release(RECORD["repository"], 55, 3, cast(Any, Environments(RECORD)))
    assert order == ["mint-actions", "revoke-actions"]


@pytest.mark.asyncio
async def test_a_record_that_fails_leaves_the_artifact_and_the_consumed_flag_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the artifact were released when its SIF was not recorded: the release only follows a recorded SIF,
    so a missing or empty store leaves the artifact, and the version unmarked, to be converted again."""
    released: list[Any] = []

    async def convert(*_args: Any) -> Any:
        return SimpleNamespace(database_id=11)

    async def release(*args: Any, **_kwargs: Any) -> None:
        released.append(args)

    async def unrecorded(*_args: Any) -> None:
        raise RuntimeError("The conversion left no image")

    monkeypatch.setattr(conversion, "convert", convert)
    monkeypatch.setattr(conversion, "release", release)
    monkeypatch.setattr(handlers, "_record_sif", unrecorded)
    _patch_ready(monkeypatch)
    with pytest.raises(RuntimeError, match="left no image"):
        await _dispatch(_version(artifact_definition(SHA)), _Environments(RECORD), _Slurm())
    assert released == []


@pytest.mark.asyncio
async def test_a_failed_conversion_gives_the_failed_steps_reason_and_leaves_the_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a failed conversion released its artifact, or reported only a generic reason when the extract step
    said why (its line in its log)."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Cluster(_Present):
        def container_log(self, _name: str, container: str) -> str:
            logs = {
                "fence": "the pod has no network\n",
                "extract": f"some noise\n{LINE_PREFIX}the image does not match the build report: 7 bytes\n",
                "copy": "",
            }
            return logs[container]

    async def wait(run: Any, _hpc: Any) -> Any:
        order.append("wait")
        raise BuildFailedError("the Job failed")

    monkeypatch.setattr(conversion, "k8s_builds", lambda: Cluster())
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    assert str(failure.value) == f"{conversion.CONVERTED_REASON}the image does not match the build report: 7 bytes"
    assert order == ["mint-actions", "download", "revoke-actions", "submit", "wait"]


@pytest.mark.asyncio
async def test_an_unfinished_conversion_is_joined_not_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a restart made a second Job for a conversion already running (two would copy into one SIF): the
    running one is awaited, and it takes no token and stages nothing of its own."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Hpc:
        async def get_hpcrun_by_ref(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(database_id=5, status="running", external_id="convert-x")

    with override_settings(**SETTINGS):
        run = await _convert(RECORD, Hpc())
    assert run.database_id == 5
    assert order == ["wait"]
    assert not _staging_of().exists()


@pytest.mark.asyncio
async def test_the_builder_app_mints_the_token_never_the_private_source_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the artifact's token came from the private-source App (github_app_id): that App is never granted
    `actions`, and the builder App is the one the builder repositories grant it to."""
    constructed: list[tuple[Any, Any]] = []

    class RecordingApp:
        def __init__(self, app_id: Any, key_file: Any) -> None:
            constructed.append((app_id, key_file))

        async def installation_token(self, *_args: Any, **_kwargs: Any) -> tuple[str, float]:
            return "token", 0.0

    monkeypatch.setattr(conversion, "GitHubApp", RecordingApp)
    with override_settings(
        builder_app_id="6152041",
        builder_app_key_file="builder.pem",
        github_app_id="5850349",
        github_app_key_file="source.pem",
    ):
        assert await conversion.mint(RECORD["repository"], conversion.READ) == "token"
    assert constructed == [("6152041", "builder.pem")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reason"), [(404, "no longer there"), (500, "did not answer")])
async def test_a_download_failure_says_whether_the_artifact_is_gone_or_GitHub_did_not_answer(
    monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    """Falsified if a GitHub outage read as a deleted artifact (a retry would be refused for good), or a missing one as
    an outage; and in both the token is revoked, no Job is made and nothing stays staged."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    request = httpx.Request("GET", "https://api.github.com/x")

    async def failing(*_args: Any, **_kwargs: Any) -> int:
        order.append("download")
        raise httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status, request=request))

    monkeypatch.setattr(conversion, "download_zip", failing)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match=reason):
        await _convert(RECORD)
    assert order == ["mint-actions", "download", "revoke-actions"]
    assert not _staging_of().exists()


@pytest.mark.asyncio
async def test_an_artifact_that_is_not_what_the_build_reported_says_so_and_stages_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a refused artifact (the wrong run's, over the cap, cut short) left a staged folder or its token."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def refused(*_args: Any, **_kwargs: Any) -> int:
        order.append("download")
        raise ArtifactError("the image is larger than the 2147483648-byte cap")

    monkeypatch.setattr(conversion, "download_zip", refused)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    assert str(failure.value) == f"{conversion.TAKEN_REASON}the image is larger than the 2147483648-byte cap"
    assert order == ["mint-actions", "download", "revoke-actions"]
    assert not _staging_of().exists()


@pytest.mark.asyncio
async def test_a_store_that_cannot_be_written_says_so_without_its_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a full or read-only shared store failed the version with no reason, or one naming the path."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    async def full(*_args: Any, **_kwargs: Any) -> int:
        order.append("download")
        raise OSError(
            28, "No space left on device", "/projects/CRBM/compose_api/prod/builder-artifacts/x/image.zip.part"
        )

    monkeypatch.setattr(conversion, "download_zip", full)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    assert str(failure.value) == f"{conversion.STAGING_REASON}No space left on device"
    assert order == ["mint-actions", "download", "revoke-actions"]


@pytest.mark.asyncio
async def test_a_cancelled_download_leaves_nothing_staged_and_its_token_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the API's shutdown in the middle of a download left the archive on the store or the token live."""
    import asyncio

    order: list[str] = []
    _order_of(monkeypatch, order)

    async def hung(*args: Any, **_kwargs: Any) -> int:
        order.append("download")
        cast(Path, args[4]).write_bytes(b"part")
        await asyncio.sleep(60)
        return 0

    monkeypatch.setattr(conversion, "download_zip", hung)
    with override_settings(**SETTINGS):
        task = asyncio.ensure_future(_convert(RECORD))
        for _ in range(100):
            if "download" in order:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert order == ["mint-actions", "download", "revoke-actions"]
    assert not _staging_of().exists()


def _age(path: Path, seconds: float) -> None:
    import time

    then = time.time() - seconds
    os.utime(path, (then, then))


def test_the_sweep_removes_staged_folders_no_job_can_still_be_reading_and_keeps_the_others() -> None:
    """Falsified if a restart's leftover (a conversion ended before its cleanup) stayed forever, or if the sweep took a
    folder a running Job still reads: only those untouched for longer than a Job's own deadline go."""
    root = get_builder_artifact_staging_root()
    for name in ("old", "recent"):
        (root / name).mkdir(parents=True)
        (root / name / STAGED_ZIP).write_bytes(b"zip")
    (root / "a-file").write_bytes(b"not a folder")
    _age(root / "old", 7200 + 3600 + 60)
    _age(root / "recent", 7200)
    _age(root / "a-file", 10**6)
    assert conversion.sweep_staging(7200 + 3600) == ["old"]
    assert sorted(p.name for p in root.iterdir()) == ["a-file", "recent"]


def test_the_sweep_never_follows_a_link_out_of_the_staging_root(tmp_path: Path) -> None:
    """Falsified if a link in the staging root led the sweep to delete what it points at."""
    root = get_builder_artifact_staging_root()
    root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (root / "link").symlink_to(outside, target_is_directory=True)
    _age(outside, 10**6)
    assert conversion.sweep_staging(60) == []
    assert (outside / "keep.txt").read_text() == "keep"


def test_the_sweep_of_a_store_with_no_staging_root_is_a_no_op() -> None:
    assert conversion.sweep_staging(60) == []


@pytest.mark.asyncio
async def test_a_conversion_sweeps_the_leftovers_of_an_earlier_one_before_it_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    _order_of(monkeypatch, order)
    left = get_builder_artifact_staging_root() / "convert-left-over"
    left.mkdir(parents=True)
    (left / STAGED_ZIP).write_bytes(b"zip")
    with override_settings(**SETTINGS, build_k8s_timeout_seconds=600):
        _age(left, 600 + conversion.STAGING_GRACE_SECONDS + 60)
        await _convert(RECORD)
    assert not left.exists()


async def _watch_until(done: Any, monkeypatch: pytest.MonkeyPatch, passes: list[int] | None = None) -> None:
    """Run the service's periodic watch (its builder pass stood in for) until ``done()``; at most five seconds."""

    async def watch(_database_service: Any) -> None:
        if passes is not None:
            passes.append(len(passes))

    monkeypatch.setattr(lifecycle, "watch_builder_versions", watch)
    watching = asyncio.create_task(lifecycle.watch_builder_versions_periodically(cast(Any, object()), 0.01))
    try:
        async with asyncio.timeout(5):
            while not done():
                await asyncio.sleep(0.01)
    finally:
        watching.cancel()


@pytest.mark.asyncio
async def test_the_periodic_watch_removes_a_cancelled_conversions_zip_though_no_conversion_is_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the zip a cancelled conversion leaves (a restart is one) stayed on the shared store until some later
    private build started: the service's own watch sweeps it, once no Job can be reading it, and leaves a folder a Job
    may still be reading (younger than the Job's deadline and the grace) alone. No conversion is started here."""
    root = get_builder_artifact_staging_root()
    for name in ("left-by-a-restart", "of-a-running-job"):
        (root / name).mkdir(parents=True)
        (root / name / STAGED_ZIP).write_bytes(b"zip")
    _age(root / "left-by-a-restart", 7200 + 3600 + 60)
    _age(root / "of-a-running-job", 7200)
    with override_settings(build_k8s_timeout_seconds=7200):
        await _watch_until(lambda: not (root / "left-by-a-restart").exists(), monkeypatch)
    assert (root / "of-a-running-job" / STAGED_ZIP).read_bytes() == b"zip"


@pytest.mark.asyncio
async def test_a_failing_sweep_does_not_stop_the_watch_or_a_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if housekeeping that raised (a store that cannot be read) ended the periodic watch, which also pulls
    the builder versions a restart left building, or refused a private build."""
    swept: list[int] = []

    def failing(_max_age: float) -> list[str]:
        swept.append(len(swept))
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(conversion, "sweep_staging", failing)
    passes: list[int] = []
    await _watch_until(lambda: len(passes) >= 3, monkeypatch, passes)
    assert len(swept) >= 3
    order: list[str] = []
    _order_of(monkeypatch, order)
    with override_settings(**SETTINGS):
        await _convert(RECORD)
    assert "download" in order


def test_a_staging_root_that_cannot_be_listed_is_logged_and_sweeps_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Falsified if the sweep raised for a root it could not list (a permission or a stale mount), which is
    housekeeping's fault and no reason to refuse every private build."""

    class Unlistable:
        def iterdir(self) -> Any:
            raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(conversion, "get_builder_artifact_staging_root", lambda: Unlistable())
    assert conversion.sweep_staging(60) == []
    assert "staging root could not be listed" in caplog.text


def test_an_archive_is_recognised_and_is_never_read_as_a_pull() -> None:
    """Falsified if the archive's name were read as a pullable image (`prebuilt_image_of`), or the archive check missed
    it: only the archive check and the record decide its path."""
    archive = artifact_definition(SHA)
    assert is_archive_definition(archive)
    assert not is_archive_definition(prebuilt_definition("ghcr.io/x/y@sha256:" + "cd" * 32))
    assert archive.containerization_engine == ContainerizationEngine.APPTAINER


def test_the_artifact_identity_depends_on_the_hash_alone() -> None:
    assert artifact_definition(SHA).representation == artifact_definition(SHA).representation
    assert artifact_definition(SHA).representation != artifact_definition("cd" * 32).representation


def test_the_artifact_name_is_recognised_as_a_builder_package_so_no_admin_can_make_it_a_version() -> None:
    """Falsified if an admin could register the artifact's name as an image version: `in_package` must recognise it
    (the 409 for a builder package's image holds)."""
    from compose_api.environments.builder import in_package

    with override_settings(**WHOLE, builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        assert in_package(f"ghcr.io/vivarium-collective/compose-builder-v2ecoli@sha256:{SHA}")


def test_a_role_build_without_its_artifact_settings_fails_at_startup() -> None:
    """Falsified if a role's builds could start with no artifact image or ConfigMap: minutes would be spent on a run
    that could never be converted."""
    with pytest.raises(ValidationError, match="BUILD_K8S_ARTIFACT_IMAGE"):
        Settings(
            **{k: v for k, v in WHOLE.items() if not k.startswith("build_k8s")},
            build_backend="k8s",
            builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)],
        )


@pytest.mark.asyncio
async def test_a_missing_accounts_configmap_fails_the_version_before_any_token_or_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a missing passwd ConfigMap let a Job be made (its pod would wait out the deadline) or a token be
    minted: the version fails at once with the reason, and nothing is created."""

    class Cluster:
        def accounts_present(self, _name: str) -> bool:
            return False

    async def no_token(*_args: Any) -> str:
        raise AssertionError("a token was minted for a version whose ConfigMap is missing")

    monkeypatch.setattr(conversion, "k8s_builds", lambda: Cluster())
    monkeypatch.setattr(conversion, "mint", no_token)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match="passwd ConfigMap"):
        await _convert(RECORD)


def test_role_builds_need_the_k8s_backend_at_startup() -> None:
    """Falsified if a role's builds could be converted under the SLURM backend, which has no conversion Job."""
    with pytest.raises(ValidationError, match="BUILD_BACKEND=k8s"):
        Settings(**WHOLE, build_backend="slurm", builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)])


@pytest.mark.parametrize(
    ("cap", "ephemeral", "roles", "starts"),
    [
        (5 * 1024**3, "20Gi", True, True),  # production: 4 x 5 GiB of scratch is the pod's 20 GiB
        (6 * 1024**3, "20Gi", True, False),  # a cap that outgrew the pod's limit
        (6 * 1024**3, "24Gi", True, True),  # raised together
        (5 * 1024**3, "20G", True, False),  # decimal gigabytes are less than binary ones
        (6 * 1024**3, "", True, True),  # the pod has no ephemeral-storage limit: nothing to outgrow
        (100 * 1024**3, "20Gi", False, True),  # no role builds: no conversion Job, so no scratch volume
    ],
)
def test_the_conversion_scratch_must_fit_the_pods_ephemeral_storage(
    cap: int, ephemeral: str, roles: bool, starts: bool
) -> None:
    """Falsified if a cap whose scratch volume (SCRATCH_CAP_FACTOR times it) is larger than the pod's own
    ephemeral-storage limit started a service that builds for a role: kubelet would evict the pod at the lower limit,
    whatever the volume's size promises, and the builder would see only a generic failure."""
    roles_given = {"builder_role_repositories": [BuilderRoleRepository(**ROLE_ENTRY)]} if roles else {}
    given = {
        **WHOLE,
        "build_backend": "k8s",
        "builder_artifact_max_bytes": cap,
        "build_k8s_ephemeral_storage": ephemeral,
        **roles_given,
    }
    if starts:
        assert Settings(**given).builder_artifact_max_bytes == cap
    else:
        with pytest.raises(ValidationError, match="BUILD_K8S_EPHEMERAL_STORAGE"):
            Settings(**given)


@pytest.mark.asyncio
async def test_a_failed_mark_after_the_delete_keeps_the_run_and_logs_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Falsified if a database error marking the artifact consumed failed the run whose image is already recorded: the
    error is logged, the run goes on, and the version stays unmarked."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Environments(_Environments):
        async def consume_artifact(self, version_id: int) -> None:
            raise RuntimeError("database went away")

    with override_settings(**SETTINGS):
        await conversion.release(RECORD["repository"], 55, 3, cast(Any, Environments(RECORD)))
    assert order == ["mint-actions", "delete-actions", "revoke-actions"]
    assert "could not be marked consumed" in caplog.text


async def _reason_from(monkeypatch: pytest.MonkeyPatch, logs: dict[str, str]) -> str:
    """The reason of a failed conversion whose containers wrote ``logs`` (the steps that never ran have no log)."""
    _order_of(monkeypatch, [])

    class Cluster(_Present):
        def container_log(self, _name: str, container: str) -> str:
            return logs.get(container, "")

    async def wait(run: Any, _hpc: Any) -> Any:
        raise BuildFailedError("the Job failed")

    monkeypatch.setattr(conversion, "k8s_builds", lambda: Cluster())
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    return str(failure.value)


@pytest.mark.asyncio
async def test_a_copy_only_line_becomes_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the copy step's own line (no SIF made) were not read: a failure there would say nothing."""
    reason = await _reason_from(monkeypatch, {"copy": f"{LINE_PREFIX}no regular image.sif was made\n"})
    assert reason == f"{conversion.CONVERTED_REASON}no regular image.sif was made"


@pytest.mark.asyncio
async def test_a_stage_line_becomes_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the stage step's line (the staged zip could not be copied) were not read."""
    reason = await _reason_from(monkeypatch, {"stage": f"{LINE_PREFIX}the staged download could not be copied\n"})
    assert reason == f"{conversion.CONVERTED_REASON}the staged download could not be copied"


@pytest.mark.asyncio
async def test_the_fences_line_becomes_the_reason_a_pod_with_a_network_is_not_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a cluster that does not enforce the network policy failed the version with no reason: the fence's
    own line says which address the pod could reach, which is what an administrator needs."""
    line = f"{LINE_PREFIX}this pod can open connections to 10.43.0.1:443: the network policy is not in force"
    reason = await _reason_from(monkeypatch, {"fence": line + "\n"})
    assert reason == conversion.CONVERTED_REASON + line.removeprefix(LINE_PREFIX)


@pytest.mark.asyncio
async def test_a_step_that_failed_without_a_line_gives_the_generic_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a step's success line, or apptainer's own output, were read as the reason: only a step's own
    prefixed failure line is."""
    reason = await _reason_from(
        monkeypatch, {"fence": "the pod has no network\n", "extract": "kept /scratch/image.tar\n", "copy": ""}
    )
    assert reason == conversion.CONVERSION_REASON


@pytest.mark.asyncio
async def test_the_last_line_wins_when_extract_and_copy_both_wrote_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the extract step's earlier line were chosen over the copy's later one: the copy runs after the
    extract, so its line is the one that says what happened last."""
    reason = await _reason_from(
        monkeypatch,
        {
            "extract": f"{LINE_PREFIX}the download was refused\n",
            "copy": f"{LINE_PREFIX}no regular image.sif was made\n",
        },
    )
    assert reason.endswith("no regular image.sif was made")
    assert "download was refused" not in reason
