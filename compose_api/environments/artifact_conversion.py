"""A private build's image, made in the cluster from its run's artifact (docs/plan-builder-versions.md, step 6).

The API process mints the tokens and reads the result; the download, check and conversion run in the artifact Job
(`simulation/build_k8s.artifact_job`). Tokens come from the builder GitHub App, the one the builder repositories grant
`actions` to, never the private-source App. `convert` makes the SIF and revokes the Job's read token whatever happens.
`release` deletes the artifact and marks it consumed, and the caller runs it only once the SIF is on the store.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import httpx

from compose_api.config import get_settings
from compose_api.environments.builder_artifacts import (
    EXPIRED_REASON,
    ArtifactError,
    artifact_metadata,
    delete_artifact,
    describe,
)
from compose_api.environments.github_app import GitHubApp, GitHubAppError
from compose_api.environments.source_credentials import revoke
from compose_api.simulation import builds
from compose_api.simulation.build_k8s import k8s_builds, submit_artifact, wait_for_build
from compose_api.simulation.builds import BuildFailedError
from compose_api.simulation.models import JobType

if TYPE_CHECKING:
    from compose_api.db.services.environments_db import EnvironmentsDatabaseService
    from compose_api.db.services.hpc_db import HPCDatabaseService
    from compose_api.simulation.models import HpcRun, SimulatorVersion

logger = logging.getLogger(__name__)

READ = {"actions": "read"}
WRITE = {"actions": "write"}
GONE_REASON = "the run's image artifact is no longer there (it was deleted, or never made): ask for the version again"
GITHUB_REASON = "GitHub did not answer for the run's image artifact: ask for the version again"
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
NO_APP_REASON = "this deployment has no builder GitHub App (BUILDER_APP_ID) to read a run's artifact"
#: the prefix of the fetch step's own line for its failure (`builder_artifacts.main`)
FETCH_PREFIX = "builder artifact: "


class ImageUnavailable(Exception):
    """A version's image cannot be made, and why: the message is the reason, for the version's page."""


async def mint(repository: str, permissions: dict[str, str]) -> str:
    """An installation token of the builder App for ``repository`` (owner/name) with ``permissions`` and nothing else.
    Never cached. The builder App is the one the builder repositories grant `actions` to; the private-source App is
    never given it (`config.py`, builder.py)."""
    settings = get_settings()
    if not settings.builder_app_id:
        raise ImageUnavailable(NO_APP_REASON)
    owner, name = repository.split("/", 1)
    app = GitHubApp(settings.builder_app_id, settings.builder_app_key_file)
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
    suffix: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> HpcRun:
    """Convert the version's artifact into its SIF, returning the conversion's run. Raises `ImageUnavailable` with the
    reason when it cannot be made. Nothing is deleted here: the caller releases the artifact once the SIF is recorded.

    An unfinished conversion of this simulator (started before a restart, or by another process) is joined, not started
    again: two Jobs would copy into the same SIF. A joined run takes no token of its own."""
    settings = get_settings()
    if not settings.build_k8s_fetch_image or not settings.build_k8s_accounts_configmap:
        raise ImageUnavailable(UNCONFIGURED_REASON)
    if record.get("consumed"):
        raise ImageUnavailable(CONSUMED_REASON)
    if not await asyncio.to_thread(k8s_builds().accounts_present, settings.build_k8s_accounts_configmap):
        raise ImageUnavailable(ACCOUNTS_MISSING_REASON)
    in_flight = await hpc_db.get_hpcrun_by_ref(ref_id=simulator_version.database_id, job_type=JobType.BUILD_CONTAINER)
    if in_flight is not None and in_flight.status not in builds.FINISHED:
        logger.info("Joining conversion run %s of simulator %s", in_flight.database_id, simulator_version.database_id)
        return await _awaited(in_flight, hpc_db)
    repository: str = record["repository"]
    artifact_id: int = record["image_artifact_id"]
    read_token = await mint(repository, READ)
    try:
        try:
            metadata = await artifact_metadata(repository, artifact_id, read_token, transport=transport)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (404, 410):
                raise ImageUnavailable(GONE_REASON) from e
            raise ImageUnavailable(GITHUB_REASON) from e
        except httpx.HTTPError as e:
            raise ImageUnavailable(GITHUB_REASON) from e
        if metadata.get("expired"):
            raise ImageUnavailable(EXPIRED_REASON)
        run = await submit_artifact(simulator_version, record, read_token, hpc_db, suffix)
        return await _awaited(run, hpc_db)
    finally:
        await revoke(read_token)


async def _awaited(run: HpcRun, hpc_db: HPCDatabaseService) -> HpcRun:
    try:
        return await wait_for_build(run, hpc_db)
    except BuildFailedError as e:
        logger.exception("The artifact conversion run %s failed", run.database_id)
        detail = await _fetch_reason(run.external_id or "")
        raise ImageUnavailable(detail or CONVERSION_REASON) from e


async def _fetch_reason(name: str) -> str | None:
    """The line a failed step wrote for its failure (the fetch's: expired, size, sha256; the copy's: no SIF made), read
    from its container's log. The last one found wins: the copy runs after the fetch, so its line is the later one."""
    found: list[str] = []
    for container in ("fetch", "copy"):
        try:
            text = await asyncio.to_thread(k8s_builds().container_log, name, container)
        except Exception:  # the Job's failure is reported either way
            logger.exception("The %s step's log of %s could not be read", container, name)
            continue
        found += [line.removeprefix(FETCH_PREFIX) for line in text.splitlines() if line.startswith(FETCH_PREFIX)]
    return f"the run's image artifact could not be taken: {found[-1][:300]}" if found else None


async def release(
    repository: str,
    artifact_id: int,
    version_id: int,
    environments_db: EnvironmentsDatabaseService,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Delete the converted artifact, then mark it consumed. Called only once the SIF is recorded on the store. A
    failure to delete leaves the artifact to its retention and the version unmarked; the image is kept either way."""
    try:
        write_token = await mint(repository, WRITE)
    except ImageUnavailable as e:
        logger.warning("Artifact %s of version %s left to its retention: %s", artifact_id, version_id, e)
        return
    try:
        await delete_artifact(repository, artifact_id, write_token, transport=transport)
    except (httpx.HTTPError, ArtifactError) as e:
        logger.warning("Artifact %s of version %s left to its retention: %s", artifact_id, version_id, describe(e))
        return
    finally:
        await revoke(write_token)
    try:
        await environments_db.consume_artifact(version_id)
    except Exception:  # the image is recorded, so the run goes on. The artifact is already gone and the version
        # unmarked: a later conversion of it would fail as gone, a visible reason, not a silent one
        logger.exception("Artifact %s of version %s could not be marked consumed", artifact_id, version_id)
