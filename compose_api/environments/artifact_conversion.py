"""A private build's image, made in the cluster from its run's artifact (docs/plan-builder-versions.md, step 6).

The API process mints the tokens and reads the result; the download, check and conversion run in the artifact Job
(`simulation/build_k8s.artifact_job`). The Job's read token is revoked whatever happens. The artifact is deleted only
after its conversion succeeds, with a write token minted for that alone. If that delete fails, the artifact is left to
its retention and the image is kept, so the version is still made; the version is marked consumed only once the
artifact is gone.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx

from compose_api.config import get_settings
from compose_api.environments.builder_artifacts import EXPIRED_REASON, ArtifactError, artifact_metadata, delete_artifact
from compose_api.environments.github_app import GitHubApp, GitHubAppError
from compose_api.environments.source_credentials import revoke
from compose_api.simulation.build_k8s import k8s_builds, submit_artifact, wait_for_build
from compose_api.simulation.builds import BuildFailedError

if TYPE_CHECKING:
    from compose_api.db.services.environments_db import EnvironmentsDatabaseService
    from compose_api.db.services.hpc_db import HPCDatabaseService
    from compose_api.simulation.models import HpcRun, SimulatorVersion

logger = logging.getLogger(__name__)

READ = {"actions": "read"}
WRITE = {"actions": "write"}
GONE_REASON = "the run's image artifact is no longer there (it was deleted, or never made): ask for the version again"
CONSUMED_REASON = (
    "this image was converted from its run's artifact, which was then deleted: it cannot be made again; "
    "ask for the version again"
)
CONVERSION_REASON = "the run's image artifact could not be converted into an image: its build's logs say why"
ARCHIVE_WITHOUT_ARTIFACT_REASON = (
    "this image has no build record holding its run's artifact, so it cannot be made: ask for the version again"
)
ACCOUNTS_MISSING_REASON = (
    "the service user's passwd ConfigMap (BUILD_K8S_ACCOUNTS_CONFIGMAP) is not deployed in this namespace: "
    "an administrator deploys it with the API (kustomize/overlays/compose-api-rke/accounts-configmap.yaml)"
)
UNCONFIGURED_REASON = "this deployment has no fetch image or accounts ConfigMap for artifact builds"


class ImageUnavailable(Exception):
    """A version's image cannot be made, and why: the message is the reason, for the version's page."""


async def mint(repository: str, permissions: dict[str, str]) -> str:
    """An installation token for ``repository`` (owner/name) with ``permissions`` and nothing else. Never cached."""
    settings = get_settings()
    if not settings.github_app_id:
        raise ImageUnavailable("this deployment has no GitHub App (GITHUB_APP_ID) to read the run's artifact")
    owner, name = repository.split("/", 1)
    app = GitHubApp(settings.github_app_id, settings.github_app_key_file)
    (access,) = permissions
    try:
        token, _expires_at = await app.installation_token(owner, [name], permissions, access=f"{access} access")
    except GitHubAppError as e:
        raise ImageUnavailable(f"GitHub did not give a token for the run's artifact: {e}") from e
    return token


async def convert(
    simulator_version: SimulatorVersion,
    version_id: int,
    record: dict[str, Any],
    hpc_db: HPCDatabaseService,
    environments_db: EnvironmentsDatabaseService,
    suffix: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> HpcRun:
    """Convert the version's artifact into its SIF, returning the Job's run. Raises `ImageUnavailable` with the reason
    when it cannot be made. The artifact is deleted, and marked consumed, only after a conversion succeeds."""
    settings = get_settings()
    if not settings.build_k8s_fetch_image or not settings.build_k8s_accounts_configmap:
        raise ImageUnavailable(UNCONFIGURED_REASON)
    if record.get("consumed"):
        raise ImageUnavailable(CONSUMED_REASON)
    if not await asyncio.to_thread(k8s_builds().accounts_present, settings.build_k8s_accounts_configmap):
        raise ImageUnavailable(ACCOUNTS_MISSING_REASON)
    repository: str = record["repository"]
    artifact_id: int = record["image_artifact_id"]
    read_token = await mint(repository, READ)
    converted = False
    try:
        try:
            metadata = await artifact_metadata(repository, artifact_id, read_token, transport=transport)
        except httpx.HTTPStatusError as e:
            raise ImageUnavailable(GONE_REASON) from e
        if metadata.get("expired"):
            raise ImageUnavailable(EXPIRED_REASON)
        run = await submit_artifact(simulator_version, record, read_token, hpc_db, suffix)
        try:
            done = await wait_for_build(run, hpc_db)
        except BuildFailedError as e:
            logger.exception("The artifact conversion of simulator %s failed", simulator_version.database_id)
            raise ImageUnavailable(CONVERSION_REASON) from e
        converted = True
        return done
    finally:
        if converted:
            await _delete_then_mark(repository, artifact_id, version_id, environments_db, transport)
        await revoke(read_token)


async def _delete_then_mark(
    repository: str,
    artifact_id: int,
    version_id: int,
    environments_db: EnvironmentsDatabaseService,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    try:
        write_token = await mint(repository, WRITE)
    except ImageUnavailable as e:
        logger.warning("Artifact %s of version %s left to its retention: %s", artifact_id, version_id, e)
        return
    try:
        await delete_artifact(repository, artifact_id, write_token, transport=transport)
    except (httpx.HTTPError, ArtifactError) as e:
        logger.warning("Artifact %s of version %s left to its retention: %s", artifact_id, version_id, e)
        return
    finally:
        await revoke(write_token)
    await environments_db.consume_artifact(version_id)
