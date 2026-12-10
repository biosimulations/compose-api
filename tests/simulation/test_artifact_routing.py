"""Where a private build's image comes from (docs/plan-builder-versions.md, step 6). The builder record's artifact
decides the conversion path; a docker-archive without one is never pulled or built; a consumed artifact cannot be made
again; an expired one says so; the artifact is deleted only after a conversion succeeds, and the tokens are revoked in
order."""

from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from compose_api.config import override_settings
from compose_api.environments import artifact_conversion as conversion
from compose_api.environments.builder_artifacts import EXPIRED_REASON
from compose_api.simulation import handlers
from compose_api.simulation.builds import BuildFailedError
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr
from compose_api.simulation.prebuilt import artifact_definition, is_archive_definition, prebuilt_definition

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
    """The cluster, as these tests need it: the passwd ConfigMap is deployed (a test overrides it to say otherwise)."""

    def accounts_present(self, _name: str) -> bool:
        return True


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
        cast(Any, object()),
        cast(Any, object()),
        "suffix",
        cast(Any, _Images()),
        cast(Any, environments),
    )


@pytest.mark.asyncio
async def test_a_version_with_an_artifact_record_is_converted_and_never_pulled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a version holding an artifact reached the pull path: its download is never asked for."""
    _patch_ready(monkeypatch)
    converted: list[Any] = []

    async def convert(version: Any, version_id: int, record: dict[str, Any], *_args: Any) -> Any:
        converted.append((version_id, record["image_sha256"]))
        return SimpleNamespace(database_id=11)

    monkeypatch.setattr(conversion, "convert", convert)
    slurm = _Slurm()
    await _dispatch(_version(artifact_definition(SHA)), _Environments(RECORD), slurm)
    assert converted == [(3, SHA)]
    assert slurm.downloads == []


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
    record = {**RECORD, "consumed": True}
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match="cannot be made again"):
        await conversion.convert(
            _version(artifact_definition(SHA)), 3, record, cast(Any, object()), cast(Any, _Environments(record)), "s"
        )


@pytest.mark.asyncio
async def test_an_expired_artifact_fails_with_the_plain_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if an expired artifact were reported as anything but expiry: the version says the artifact expired
    before it was taken, and asks for the version again."""
    minted: list[str] = []

    async def mint(repository: str, permissions: dict[str, str]) -> str:
        minted.append(next(iter(permissions)))
        return "read-token"

    async def revoke(token: str) -> bool:
        return True

    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"expired": True, "name": "image"}))
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable) as failure:
        await conversion.convert(
            _version(artifact_definition(SHA)), 3, RECORD, cast(Any, object()), cast(Any, _Environments(RECORD)), "s",
            transport=transport,
        )  # fmt: skip
    assert str(failure.value) == EXPIRED_REASON
    assert "expired before it was taken" in EXPIRED_REASON


@pytest.mark.asyncio
async def test_a_good_conversion_deletes_the_artifact_then_revokes_and_marks_it_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if the artifact were left behind after a good conversion, or if the write token outlived its delete:
    delete, then revoke the write token, then mark it consumed, then revoke the read token."""
    order: list[str] = []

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
        return SimpleNamespace(database_id=11)

    async def wait(run: Any, _hpc: Any) -> Any:
        order.append("wait")
        return run

    async def delete(repository: str, artifact_id: int, token: str, transport: Any = None) -> None:
        order.append(f"delete-{token.split('-')[0]}")

    class Environments(_Environments):
        async def consume_artifact(self, version_id: int) -> None:
            order.append("consume")

    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    monkeypatch.setattr(conversion, "artifact_metadata", metadata)
    monkeypatch.setattr(conversion, "submit_artifact", submit)
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    monkeypatch.setattr(conversion, "delete_artifact", delete)
    with override_settings(**SETTINGS):
        await conversion.convert(
            _version(artifact_definition(SHA)), 3, RECORD, cast(Any, object()), cast(Any, Environments(RECORD)), "s"
        )
    assert order == [
        "mint-actions",
        "submit",
        "wait",
        "mint-actions",
        "delete-actions",
        "revoke-actions",
        "consume",
        "revoke-actions",
    ]


@pytest.mark.asyncio
async def test_a_failed_conversion_revokes_the_token_and_leaves_the_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    """Falsified if a failed conversion deleted its artifact (it must stay for its retention) or kept its token."""
    order: list[str] = []

    async def mint(repository: str, permissions: dict[str, str]) -> str:
        order.append("mint")
        return "read-token"

    async def revoke(token: str) -> bool:
        order.append("revoke")
        return True

    async def metadata(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"expired": False}

    async def submit(*_args: Any) -> Any:
        return SimpleNamespace(database_id=11)

    async def wait(run: Any, _hpc: Any) -> Any:
        raise BuildFailedError("the fetch refused the archive")

    async def delete(*_args: Any, **_kwargs: Any) -> None:
        order.append("delete")

    monkeypatch.setattr(conversion, "mint", mint)
    monkeypatch.setattr(conversion, "revoke", revoke)
    monkeypatch.setattr(conversion, "artifact_metadata", metadata)
    monkeypatch.setattr(conversion, "submit_artifact", submit)
    monkeypatch.setattr(conversion, "wait_for_build", wait)
    monkeypatch.setattr(conversion, "delete_artifact", delete)
    with override_settings(**SETTINGS), pytest.raises(conversion.ImageUnavailable, match="could not be converted"):
        await conversion.convert(
            _version(artifact_definition(SHA)), 3, RECORD, cast(Any, object()), cast(Any, _Environments(RECORD)), "s"
        )
    assert order == ["mint", "revoke"]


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
    from compose_api.config import BuilderRoleRepository
    from compose_api.environments.builder import in_package
    from tests.fixtures.builder_fixtures import ROLE_ENTRY, WHOLE

    with override_settings(**WHOLE, builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        assert in_package(f"ghcr.io/vivarium-collective/compose-builder-v2ecoli@sha256:{SHA}")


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
        await conversion.convert(
            _version(artifact_definition(SHA)), 3, RECORD, cast(Any, object()), cast(Any, _Environments(RECORD)), "s"
        )
