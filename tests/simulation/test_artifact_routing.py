"""Where a private build's image comes from (docs/plan-builder-versions.md, step 6). The builder record's artifact
decides the conversion path; a docker-archive without one is never pulled or built; a consumed artifact cannot be made
again; an expired one says so. The artifact is released only once its SIF is on the store, and the tokens are the
builder App's, revoked in order."""

from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from pydantic import ValidationError

from compose_api.config import BuilderRoleRepository, Settings, override_settings
from compose_api.environments import artifact_conversion as conversion
from compose_api.environments.builder_artifacts import EXPIRED_REASON
from compose_api.simulation import handlers
from compose_api.simulation.builds import BuildFailedError
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr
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
    "build_k8s_fetch_image": "ghcr.io/biosimulations/compose-api:0.7.130",
    "build_k8s_accounts_configmap": "acc",
}


class _Present:
    """The cluster, as these tests need it: the passwd ConfigMap is deployed, and no fetch log (a test overrides)."""

    def accounts_present(self, _name: str) -> bool:
        return True

    def container_log(self, _name: str, _container: str) -> str:
        return ""


class _NoRun:
    """The run records: none unfinished for the simulator (a test overrides it to have one)."""

    async def get_hpcrun_by_ref(self, **_kwargs: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conversion, "k8s_builds", lambda: _Present())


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
    """Record the token, Job, delete and release steps in the order they happen (tokens by access)."""

    async def mint(repository: str, permissions: dict[str, str]) -> str:
        access = next(iter(permissions))
        order.append(f"mint-{access}")
        return f"{access}-token"

    async def revoke(token: str) -> bool:
        order.append(f"revoke-{token.split('-')[0]}")
        return True

    async def metadata(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"expired": False}

    async def submit(*_args: Any) -> Any:
        order.append("submit")
        return SimpleNamespace(database_id=11, external_id="convert-x")

    async def wait(run: Any, _hpc: Any) -> Any:
        order.append("wait")
        return run

    async def delete(repository: str, artifact_id: int, token: str, transport: Any = None) -> None:
        order.append(f"delete-{token.split('-')[0]}")

    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    monkeypatch.setattr(conversion, "artifact_metadata", metadata)
    monkeypatch.setattr(conversion, "submit_artifact", submit)
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    monkeypatch.setattr(conversion, "delete_artifact", delete)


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

    async def expired(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"expired": True}

    monkeypatch.setattr(conversion, "artifact_metadata", expired)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    assert str(failure.value) == EXPIRED_REASON
    assert order == ["mint-actions", "revoke-actions"], "the read token is revoked; no Job is made"


@pytest.mark.asyncio
async def test_a_conversion_deletes_nothing_and_revokes_its_read_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the artifact were deleted before its SIF is on the store: convert only makes the SIF; the read
    token is revoked; the artifact waits for `release`."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    with override_settings(**SETTINGS):
        await _convert(RECORD)
    assert order == ["mint-actions", "submit", "wait", "revoke-actions"]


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
async def test_a_failed_conversion_gives_the_fetch_steps_reason_and_leaves_the_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if a failed conversion released its artifact, kept its token, or reported only a generic reason when
    the fetch step said why (its line in its log)."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Cluster(_Present):
        def container_log(self, _name: str, container: str) -> str:
            logs = {
                "fetch": (
                    "some noise\nbuilder artifact: the run's image artifact expired before it was taken; ask again\n"
                ),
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
    assert "expired before it was taken" in str(failure.value)
    assert order == ["mint-actions", "submit", "wait", "revoke-actions"]


@pytest.mark.asyncio
async def test_an_unfinished_conversion_is_joined_not_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a restart made a second Job for a conversion already running (two would copy into one SIF): the
    running one is awaited, and it takes no token of its own."""
    order: list[str] = []
    _order_of(monkeypatch, order)

    class Hpc:
        async def get_hpcrun_by_ref(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(database_id=5, status="running", external_id="convert-x")

    with override_settings(**SETTINGS):
        run = await _convert(RECORD, Hpc())
    assert run.database_id == 5
    assert order == ["wait"]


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
async def test_a_metadata_failure_says_whether_the_artifact_is_gone_or_GitHub_did_not_answer(
    monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    """Falsified if a GitHub outage read as a deleted artifact (a retry would be refused for good), or a missing one as
    an outage."""
    order: list[str] = []
    _order_of(monkeypatch, order)
    request = httpx.Request("GET", "https://api.github.com/x")

    async def failing(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status, request=request))

    monkeypatch.setattr(conversion, "artifact_metadata", failing)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match=reason):
        await _convert(RECORD)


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
    """Falsified if a role's builds could start with no fetch image or ConfigMap: minutes would be spent on a run that
    could never be converted."""
    with pytest.raises(ValidationError, match="BUILD_K8S_FETCH_IMAGE"):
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

    class Cluster(_Present):
        def container_log(self, _name: str, container: str) -> str:
            return logs.get(container, "")

    async def wait(run: Any, _hpc: Any) -> Any:
        raise BuildFailedError("the Job failed")

    async def metadata(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"expired": False}

    async def submit(*_args: Any) -> Any:
        return SimpleNamespace(database_id=11, external_id="convert-x")

    async def mint(repository: str, permissions: dict[str, str]) -> str:
        return "token"

    async def revoke(token: str) -> bool:
        return True

    monkeypatch.setattr(conversion, "k8s_builds", lambda: Cluster())
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    monkeypatch.setattr(conversion, "artifact_metadata", metadata)
    monkeypatch.setattr(conversion, "submit_artifact", submit)
    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await _convert(RECORD)
    return str(failure.value)


@pytest.mark.asyncio
async def test_a_copy_only_line_becomes_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the copy step's own line (no SIF made) were not read: a failure there would say nothing."""
    reason = await _reason_from(monkeypatch, {"copy": "builder artifact: no regular image.sif was made\n"})
    assert reason.endswith("no regular image.sif was made")


@pytest.mark.asyncio
async def test_the_last_line_wins_when_fetch_and_copy_both_wrote_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if the fetch step's earlier line were chosen over the copy's later one: the copy runs after the
    fetch, so its line is the one that says what happened last."""
    reason = await _reason_from(
        monkeypatch,
        {
            "fetch": "builder artifact: the download was refused\n",
            "copy": "builder artifact: no regular image.sif was made\n",
        },
    )
    assert reason.endswith("no regular image.sif was made")
    assert "download was refused" not in reason
