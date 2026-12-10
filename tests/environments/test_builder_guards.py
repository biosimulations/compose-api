"""What a builder version's image and its run are kept from (docs/plan-builder-versions.md, B4a): an image in the
builder's package, or one a builder version holds, is never made an image version, which would read it back here,
running code no one reviewed; and a builder version, locked and built on GitHub, holds none of the slots of the
mash-ups being made here (D7.5). Against the real database; the routes' refusals are tested with the routes
(test_version_routes, test_user_versions)."""

import pytest

from compose_api.config import BuilderRoleRepository, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import builder, lifecycle
from compose_api.simulation.models import VersionState
from tests.api.test_builder_fetch import _dispatched, _resolving
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import ROLE_ENTRY, WHOLE
from tests.simulation.test_builder_pull_only import _held

DIGEST = "sha256:" + "cd" * 32


@pytest.mark.parametrize(
    ("image", "in_it"),
    [
        (f"ghcr.io/biosimulations/compose-builder@{DIGEST}", True),
        (f"GHCR.IO/biosimulations/compose-builder@{DIGEST}", True),  # a registry's host is not cased
        (f"ghcr.io:443/biosimulations/compose-builder@{DIGEST}", True),  # its own port, written out
        (f"ghcr.io:0443/biosimulations/compose-builder:v1@{DIGEST}", True),  # the digest is what is pulled, not v1
        (f"ghcr.io/biosimulations/compose-builder:latest@{DIGEST}", True),
        # a path cased so is never pulled (a registry's paths are lowercase): refusing it costs nothing
        (f"ghcr.io/BioSimulations/Compose-Builder@{DIGEST}", True),
        (f"ghcr.io/biosimulations/compose-builder-2@{DIGEST}", False),
        (f"ghcr.io/biosimulations/other@{DIGEST}", False),
        (f"ghcr.io/someone/compose-builder@{DIGEST}", False),
        (f"docker.io/biosimulations/compose-builder@{DIGEST}", False),
        (f"biosimulations/compose-builder@{DIGEST}", False),  # no registry named: Docker Hub's
        (f"compose-builder@{DIGEST}", False),
    ],
)
def test_an_image_is_in_the_builder_repositorys_package_however_it_is_written(image: str, in_it: bool) -> None:
    with override_settings(**WHOLE):
        assert builder.in_package(image) is in_it
    assert not builder.in_package(image)  # no builder repository configured: there is no builder's package


def test_an_image_in_a_roles_builder_package_is_in_a_builder_package() -> None:
    """Falsified if only the public package is known: a role's builder repository's images are built from code no one
    reviewed too, so one made an image version would be read back here."""
    image = f"ghcr.io/{ROLE_ENTRY['repository']}@{DIGEST}"
    with override_settings(**WHOLE):
        assert not builder.in_package(image)
    with override_settings(**WHOLE, builder_role_repositories=[BuilderRoleRepository(**ROLE_ENTRY)]):
        assert builder.in_package(image)


@pytest.mark.asyncio
async def test_a_builder_version_holds_no_slot_of_the_mash_ups_made_here(database_service: DatabaseServiceSQL) -> None:
    """D7.5's slots count the mash-up versions being locked or built here. A builder version's run locks and builds it
    on GitHub, and here its image is only pulled: it holds none, awaiting its run (up to a day) or pulled. A mash-up
    version with no `builder` record holds one: one locked here, and, until the route that makes builder versions
    makes them with the record, a builder version whose dispatch was cut short."""
    environments_db = database_service.get_environments_db()
    before = await lifecycle._builds_under_way(database_service)
    await _dispatched(database_service, run_id="13801230001")
    pulled = await _dispatched(database_service, run_id="13801230002")
    await environments_db.set_state(pulled.database_id, VersionState.BUILDING)
    assert await lifecycle._builds_under_way(database_service) == before
    await _resolving(database_service)
    assert await lifecycle._builds_under_way(database_service) == before + 1


@pytest.mark.asyncio
async def test_a_digest_is_a_builder_versions_while_a_builder_version_holds_it(
    database_service: DatabaseServiceSQL,
) -> None:
    """In any repository: the record, not the builder repository configured now, says so. An administrator's version
    of an image is not a builder version's."""
    environments_db = database_service.get_environments_db()
    held, _ = await _held(database_service, builder=True)
    administrators, _ = await _held(database_service, builder=False)
    assert held.image is not None and administrators.image is not None
    assert await environments_db.builder_digest(held.image.rpartition("@")[2])
    assert not await environments_db.builder_digest(administrators.image.rpartition("@")[2])
