"""A private build's image, made in the cluster from its run's artifact (docs/plan-builder-versions.md, step 6).

The API process takes the artifact: it mints a read token from the builder GitHub App (the one the builder repositories
grant `actions` to, never the private-source App), streams the zip to a staging folder on the shared store, and revokes
the token, all before the conversion Job exists. The Job (`simulation/build_k8s.artifact_job`) opens the archive and
makes the SIF with no token and no network. `convert` removes the staging folder when its conversion ends or fails (a
Job still running then fails at its extract, and the next request makes it again); a cancelled conversion leaves it to
`sweep_staging`, since its Job may still be reading it. The sweep runs from the service's periodic watch
(`lifecycle.watch_builder_versions_periodically`, at startup and then every interval) and before each new conversion, so
a leftover never waits for the next private build. `release` deletes the artifact and marks it consumed, and the caller
runs it only once the SIF is on the store.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from compose_api.config import get_settings
from compose_api.environments.artifact_extract import LINE_PREFIX, STAGED_ZIP
from compose_api.environments.builder_artifacts import (
    EXPIRED_REASON,
    ArtifactError,
    ArtifactExpired,
    delete_artifact,
    describe,
    download_zip,
)
from compose_api.environments.github_app import GitHubApp, GitHubAppError
from compose_api.environments.source_credentials import revoke
from compose_api.simulation import builds
from compose_api.simulation.build_k8s import conversion_name, k8s_builds, submit_artifact, wait_for_build
from compose_api.simulation.builds import BuildFailedError
from compose_api.simulation.hpc_utils import get_builder_artifact_staging_dir, get_builder_artifact_staging_root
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
UNCONFIGURED_REASON = "this deployment has no artifact image or accounts ConfigMap for artifact builds"
NO_APP_REASON = "this deployment has no builder GitHub App (BUILDER_APP_ID) to read a run's artifact"
TAKEN_REASON = "the run's image artifact could not be taken: "
CONVERTED_REASON = "the run's image artifact could not be converted: "
STAGING_REASON = "the run's image artifact could not be written to the shared store: "
#: a Job's staging folder is kept this long past the Job's own deadline (when no Job can still be reading it), the
#: longest a restart can leave one behind
STAGING_GRACE_SECONDS = 3600
#: the Job's steps that write a `LINE_PREFIX` line for their failure, in the order they run
STEPS = ("fence", "stage", "extract", "copy")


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
    reason when it cannot be made. Nothing is deleted here but the staged zip: the caller releases the artifact once the
    SIF is recorded.

    An unfinished conversion of this simulator (started before a restart, or by another process) is joined, not started
    again: two Jobs would copy into the same SIF. A joined run stages nothing of its own."""
    settings = get_settings()
    if not settings.build_k8s_artifact_image or not settings.build_k8s_accounts_configmap:
        raise ImageUnavailable(UNCONFIGURED_REASON)
    if record.get("consumed"):
        raise ImageUnavailable(CONSUMED_REASON)
    if not await asyncio.to_thread(k8s_builds().accounts_present, settings.build_k8s_accounts_configmap):
        raise ImageUnavailable(ACCOUNTS_MISSING_REASON)
    in_flight = await hpc_db.get_hpcrun_by_ref(ref_id=simulator_version.database_id, job_type=JobType.BUILD_CONTAINER)
    if in_flight is not None and in_flight.status not in builds.FINISHED:
        logger.info("Joining conversion run %s of simulator %s", in_flight.database_id, simulator_version.database_id)
        return await _awaited(in_flight, hpc_db)
    await sweep_stale()
    staging = await stage(record, conversion_name(simulator_version, suffix), transport=transport)
    try:
        run = await submit_artifact(simulator_version, record, staging, hpc_db, suffix)
        converted = await _awaited(run, hpc_db)
    except asyncio.CancelledError:
        # a restart or a cancelled request does not end the Job, which may not have opened the zip yet, and whoever asks
        # next joins its run: the folder is left to `sweep_staging`, which removes it once no Job can be reading it
        raise
    except BaseException:
        # the conversion ends here, whatever ended it: a Job that has not copied the zip yet fails at its stage step,
        # one that has goes on to write the same SIF through its own partial file, and the next request starts afresh
        await asyncio.to_thread(_remove, staging)
        raise
    await asyncio.to_thread(_remove, staging)
    return converted


async def stage(record: dict[str, Any], job_name: str, *, transport: httpx.AsyncBaseTransport | None = None) -> Path:
    """Download the record's artifact (a zip) to the folder staged for the Job ``job_name``, and return that folder.
    The read token lives only for the download: it is revoked before this returns (or fails), so no token exists while
    the Job, which opens the archive, runs. Raises `ImageUnavailable` with the reason when the artifact cannot be taken;
    the folder is removed then."""
    settings = get_settings()
    repository: str = record["repository"]
    staging = get_builder_artifact_staging_dir(job_name)
    token = await mint(repository, READ)
    try:
        await asyncio.to_thread(_fresh_folder, staging)
        await download_zip(
            repository,
            int(record["run_id"]),
            int(record["image_artifact_id"]),
            token,
            staging / STAGED_ZIP,
            int(record["image_bytes"]),
            settings.builder_artifact_max_bytes,
            transport=transport,
        )
    except BaseException as e:  # cancelled as well: nothing is left staged
        await asyncio.to_thread(_remove, staging)
        reason = _staging_reason(e)
        if reason is None:
            raise
        raise ImageUnavailable(reason) from e
    finally:
        await revoke(token)
    return staging


def _staging_reason(error: BaseException) -> str | None:
    """The reason a download failed, as the version's page says it (None for a failure that is not the artifact's)."""
    if isinstance(error, ArtifactExpired):
        return EXPIRED_REASON
    if isinstance(error, ArtifactError):
        return f"{TAKEN_REASON}{error}"
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (404, 410):
        return GONE_REASON
    if isinstance(error, httpx.HTTPError):
        logger.warning("GitHub did not give the run's artifact: %s", describe(error))
        return GITHUB_REASON
    if isinstance(error, OSError):
        logger.error("The run's artifact could not be staged: %s", error)
        return f"{STAGING_REASON}{error.strerror or type(error).__name__}"
    return None


def _remove(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _fresh_folder(path: Path) -> None:
    """An empty folder at ``path``, owner-only: nothing of an earlier attempt's is kept."""
    _remove(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.mkdir(mode=0o700)


def sweep_staging(max_age_seconds: float, now: float | None = None) -> list[str]:
    """Remove the staging folders a restart left behind (it ended their conversion before the cleanup) that no Job can
    still be reading: those untouched for ``max_age_seconds``, longer than a Job's own deadline. The names removed."""
    cutoff = (time.time() if now is None else now) - max_age_seconds
    try:
        entries = list(get_builder_artifact_staging_root().iterdir())
    except FileNotFoundError:
        return []
    except OSError:  # a store that cannot be listed is housekeeping's fault, never a reason to refuse a conversion
        logger.exception("The artifact staging root could not be listed")
        return []
    swept: list[str] = []
    for entry in entries:
        try:
            if entry.is_dir() and not entry.is_symlink() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry)
                swept.append(entry.name)
        except OSError:
            logger.exception("The stale staging folder %s could not be removed", entry.name)
    if swept:
        logger.info("Removed stale artifact staging folders: %s", ", ".join(sorted(swept)))
    return swept


async def sweep_stale() -> None:
    """One pass of `sweep_staging` at the age no Job can still be reading (its own deadline and the grace). Called by
    the service's periodic watch and before each conversion. A failure is logged, never raised: housekeeping stops
    neither the watch nor a conversion."""
    try:
        await asyncio.to_thread(sweep_staging, get_settings().build_k8s_timeout_seconds + STAGING_GRACE_SECONDS)
    except Exception:
        logger.exception("Sweeping the artifact staging folders failed")


async def _awaited(run: HpcRun, hpc_db: HPCDatabaseService) -> HpcRun:
    try:
        return await wait_for_build(run, hpc_db)
    except BuildFailedError as e:
        logger.exception("The artifact conversion run %s failed", run.database_id)
        detail = await _step_reason(run.external_id or "")
        raise ImageUnavailable(detail or CONVERSION_REASON) from e


async def _step_reason(name: str) -> str | None:
    """The line a failed step wrote for its failure (the fence's: the pod has a network; the extract's: size, sha256;
    the copy's: no SIF made), read from its container's log. The last one found wins: the steps run in order, so the
    last line is what happened last."""
    found: list[str] = []
    for container in STEPS:
        try:
            text = await asyncio.to_thread(k8s_builds().container_log, name, container)
        except Exception:  # the Job's failure is reported either way
            logger.exception("The %s step's log of %s could not be read", container, name)
            continue
        found += [line.removeprefix(LINE_PREFIX) for line in text.splitlines() if line.startswith(LINE_PREFIX)]
    return f"{CONVERTED_REASON}{found[-1][:300]}" if found else None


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
