"""Which builder version's artifact a simulator's conversion starts from (docs/plan-builder-versions.md, step 6): the
newest version that is not failed or retired, else the newest holding one, read from the real database."""

from typing import Any

import pytest

from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import VersionSource
from compose_api.simulation.builds import simulator_for
from compose_api.simulation.models import VersionState
from compose_api.simulation.prebuilt import artifact_definition
from tests.fixtures.builder_fixtures import stamp_builder_record

# one definition per test: the database is shared between tests, so each test finds only its own rows
SHA_FIRST = "ab" * 32
SHA_SECOND = "cd" * 32


async def _builder_version(
    database_service: DatabaseServiceSQL, sha: str, run_id: int, state: VersionState
) -> tuple[int, str]:
    """A version holding an artifact of ``run_id``, in ``state``, of the one simulator of the artifact's definition."""
    simulator = await simulator_for(database_service.get_simulator_db(), artifact_definition(sha))
    environments_db = database_service.get_environments_db()
    # one environment per version: create_version returns the existing version of a simulator within an environment
    version, _ = await environments_db.create_version(
        f"lookup-{run_id}", "prebuilt", simulator.database_id, VersionSource(image=f"ghcr.io/x/y@sha256:{run_id:064d}")
    )
    await stamp_builder_record(
        database_service, version.database_id, {"artifact": {"run_id": run_id, "image_sha256": sha}}
    )
    await environments_db.set_state(version.database_id, state)
    return version.database_id, simulator.container_def_hash


def _run_of(found: tuple[int, dict[str, Any]] | None) -> int | None:
    return None if found is None else found[1]["run_id"]


@pytest.mark.asyncio
async def test_the_newest_live_version_holding_an_artifact_is_the_one_chosen(
    database_service: DatabaseServiceSQL,
) -> None:
    """Falsified if the oldest version were chosen (a newer conversion would start from an older run's artifact), or a
    failed version were chosen over a live one."""
    _, definition_hash = await _builder_version(database_service, SHA_FIRST, 1, VersionState.READY)
    environments_db = database_service.get_environments_db()
    live, _ = await _builder_version(database_service, SHA_FIRST, 2, VersionState.READY)
    await _builder_version(database_service, SHA_FIRST, 3, VersionState.FAILED)

    assert _run_of(await environments_db.builder_artifact_of(definition_hash)) == 2
    await environments_db.set_state(live, VersionState.RETIRED)
    assert _run_of(await environments_db.builder_artifact_of(definition_hash)) == 1, "a retired one is passed over"


@pytest.mark.asyncio
async def test_with_only_failed_or_retired_versions_the_newest_holding_one_is_the_fallback(
    database_service: DatabaseServiceSQL,
) -> None:
    """Falsified if a version with no live one left were refused: its artifact is still the one the image came from."""
    _, definition_hash = await _builder_version(database_service, SHA_SECOND, 1, VersionState.RETIRED)
    await _builder_version(database_service, SHA_SECOND, 2, VersionState.FAILED)
    environments_db = database_service.get_environments_db()
    assert _run_of(await environments_db.builder_artifact_of(definition_hash)) == 2
