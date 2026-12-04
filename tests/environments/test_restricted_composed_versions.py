"""A composed version restricted to its creator is held to the rule a user version is
(docs/plan-environment-versions.md, "User versions"): only its creator, and the environment administrators, run it,
and no run is given it as the version of a mash-up. The prebuilt path (``create_version``) always kept it; the
composed path (``create_resolving``) dropped ``restricted_to``, and ``mash_up_for`` took the first version a mash-up
had, whoever it was restricted to."""

import pytest
from sqlalchemy import update

from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import VersionSource
from compose_api.db.tables.environment_tables import ORMEnvironmentVersion
from compose_api.environments import lifecycle
from compose_api.simulation.models import VersionState
from tests.environments.test_mash_up_creation import NEEDED, fresh  # noqa: F401
from tests.fixtures.mash_up_fixtures import Locks

CREATOR = "auth0|creator"
ANOTHER = "auth0|another"


def _source(restricted_to: str | None) -> VersionSource:
    return VersionSource(spec={"entries": []}, origin="registry", created_by=CREATOR, restricted_to=restricted_to)


@pytest.mark.asyncio
async def test_a_composed_version_made_for_its_creator_alone_is_stored_restricted_to_them(
    database_service: DatabaseServiceSQL,
) -> None:
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    mine = await environments_db.create_resolving(name, "mash-up", _source(CREATOR))
    everyones = await environments_db.create_resolving(name, "mash-up", _source(None))
    assert (mine.restricted_to, everyones.restricted_to) == (CREATOR, None)
    stored = await environments_db.get_by_number(name, mine.number)  # what a later request reads, not what was returned
    assert stored is not None and stored.restricted_to == CREATOR


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [ANOTHER, CREATOR], ids=["another user's run", "its creator's run"])
async def test_a_run_is_not_given_a_version_of_a_mash_up_that_is_restricted_to_someone(
    caller: str, database_service: DatabaseServiceSQL, locks: Locks, builds: list[str]
) -> None:
    """A run is given the default, or the first version a mash-up has: a restricted version is neither, for anyone (its
    creator names its number to run it). The version is restricted through the table, not through ``create_resolving``,
    so this holds whether or not the path that made it stored the restriction."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    first = await environments_db.create_resolving(name, "mash-up", _source(None))
    async with database_service.async_sessionmaker() as session, session.begin():
        await session.execute(
            update(ORMEnvironmentVersion)
            .where(ORMEnvironmentVersion.id == first.database_id)
            .values(restricted_to=CREATOR)
        )
    assert await environments_db.get_default(name) is None  # a run takes the first version a mash-up has
    given, simulator = await lifecycle.mash_up_for(database_service, NEEDED, caller)
    assert given.number == 2 and given.restricted_to is None, f"{given.label} was given to a run"
    assert simulator is not None and given.state in (VersionState.BUILDING, VersionState.READY)
    assert (await environments_db.get_default(name)).number == 2  # type: ignore[union-attr]
    kept = await environments_db.get_by_number(name, 1)
    assert kept is not None and kept.restricted_to == CREATOR  # the restricted version is left as it was
    assert len(locks.asked) == 1  # the run's own version was locked; the restricted one was not reused


@pytest.mark.asyncio
async def test_a_version_of_a_mash_up_that_is_everyones_is_still_used_by_a_run(
    database_service: DatabaseServiceSQL, locks: Locks, builds: list[str]
) -> None:
    """The same set is never built twice (D7.5): only a restricted version is passed over. A mash-up whose first
    version is under way (made by an administrator, no default yet) is what the next run is given."""
    environments_db = database_service.get_environments_db()
    name = lifecycle.mash_up_name(NEEDED)
    await environments_db.ensure_mash_up(name, sorted(NEEDED))
    first = await environments_db.create_resolving(name, "mash-up", _source(None))
    given, started = await lifecycle.mash_up_for(database_service, NEEDED, ANOTHER)
    assert (given.number, started) == (first.number, None) and locks.asked == []
