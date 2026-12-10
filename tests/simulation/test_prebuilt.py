"""Prebuilt simulator images: a request names an owner-published image the deployment lists."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import BackgroundTasks, FastAPI
from httpx import ASGITransport, AsyncClient

from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments.versions import prebuilt_images, prebuilt_names
from compose_api.simulation import handlers
from compose_api.simulation.containerization import ContainerizationEngine
from compose_api.simulation.hpc_utils import get_singularity_hash
from compose_api.simulation.job_monitor import JobMonitor
from compose_api.simulation.models import (
    EnvironmentImage,
    ImageKind,
    RemoteContainerImage,
    SimulationFileType,
    SimulationRequest,
    SimulatorVersion,
)
from compose_api.simulation.prebuilt import (
    prebuilt_definition,
    prebuilt_image_of,
)
from compose_api.simulation.simulation_service import SimulationService
from tests.fixtures.mocks import TestBackgroundTask
from tests.fixtures.postgres_fixtures import register_prebuilt, shared_definition, unregister_prebuilt

PREBUILT = "viva-pde-particle"  # the prebuilt environment environments.yaml declares
IMAGE = "ghcr.io/example/simulator@sha256:" + "0" * 64


def test_definition_is_just_the_image() -> None:
    definition = prebuilt_definition(IMAGE)
    assert definition.representation == f"Bootstrap: docker\nFrom: {IMAGE}\n"
    assert definition.containerization_engine == ContainerizationEngine.APPTAINER
    assert prebuilt_image_of(definition) == IMAGE


def test_the_shared_definition_names_no_prebuilt_image() -> None:
    shared = shared_definition()
    assert prebuilt_image_of(shared) is None


class _NoArtifacts:
    """The environments database of a pull with no builder record holding an artifact (asked first, before any pull)."""

    async def builder_artifact_of(self, _container_def_hash: str) -> None:
        return None

    async def held_by_builder_version(self, _container_def_hash: str) -> bool:
        return False


@pytest.mark.asyncio
async def test_only_a_declared_prebuilt_environment_with_a_default_is_offered(
    database_service: DatabaseServiceSQL,
) -> None:
    """D8.3: what a deployment offers of a prebuilt environment is its default version's image."""
    await register_prebuilt(database_service, PREBUILT, IMAGE)
    assert (await prebuilt_images(database_service))[PREBUILT] == IMAGE
    assert (await prebuilt_names(database_service))[IMAGE] == PREBUILT
    await unregister_prebuilt(database_service, PREBUILT)
    assert PREBUILT not in await prebuilt_images(database_service)
    assert (await prebuilt_names(database_service))[IMAGE] == PREBUILT  # its runs are still named for it


@pytest.mark.asyncio
async def test_run_simulation_records_the_prebuilt_simulator(
    database_service: DatabaseServiceSQL, simulation_request: SimulationRequest
) -> None:
    """The submission's simulator version is the image's definition, distinct from the shared one."""
    request = simulation_request.model_copy(update={"simulator": PREBUILT})
    await register_prebuilt(database_service, PREBUILT, IMAGE)
    experiment = await handlers.run_simulation(
        simulation_request=request,
        database_service=database_service,
        simulation_service_slurm=cast(SimulationService, None),  # used only by the background job
        job_monitor=cast(JobMonitor, None),
        background_tasks=TestBackgroundTask(),  # not run: no cluster needed
    )
    simulator = await database_service.get_simulator_db().get_simulator(simulator_id=experiment.simulator_database_id)
    assert simulator is not None
    assert simulator.container_def.representation == prebuilt_definition(IMAGE).representation
    assert simulator.container_def_hash == get_singularity_hash(prebuilt_definition(IMAGE))


class _RecordingService:
    """Records what would be pulled; the pull succeeds, so nothing is built."""

    def __init__(self) -> None:
        self.pulled: list[RemoteContainerImage] = []

    async def download_container(self, remote_container_image: RemoteContainerImage) -> None:
        self.pulled.append(remote_container_image)


def _version(definition_text: str) -> SimulatorVersion:
    definition = prebuilt_definition(IMAGE).model_copy(update={"representation": definition_text})
    return SimulatorVersion(
        container_def=definition,
        container_def_hash=get_singularity_hash(definition),
        packages=None,
        database_id=1,
        created_at=None,
    )


class _NoImages:
    """No image recorded yet; records what the pull leaves (the store is not mounted here, so records are trusted)."""

    async def get_available_image(self, simulator_id: int, kind: ImageKind) -> None:
        return None

    async def record_image(self, simulator_id: int, kind: ImageKind, location: str, **_: object) -> EnvironmentImage:
        return EnvironmentImage(database_id=1, simulator_id=simulator_id, kind=kind, location=location)


@pytest.mark.asyncio
async def test_a_prebuilt_simulator_is_pulled_from_its_own_image() -> None:
    service = _RecordingService()
    await handlers._download_or_build_container(
        simulation_service_slurm=cast(Any, service),
        simulator_version=_version(prebuilt_definition(IMAGE).representation),
        hpc_db=cast(Any, None),
        job_monitor=cast(Any, None),
        random_string="abc1234",
        simulator_db=cast(Any, _NoImages()),
        environments_db=cast(Any, _NoArtifacts()),
    )
    assert [p.source_url for p in service.pulled] == [f"docker://{IMAGE}"]


@pytest.mark.asyncio
async def test_the_shared_simulator_is_still_pulled_by_hash() -> None:
    service = _RecordingService()
    shared = shared_definition()
    version = _version(shared.representation)
    with override_settings(simulator_image_repository="ghcr.io/example/registry_env"):
        await handlers._download_or_build_container(
            simulation_service_slurm=cast(Any, service),
            simulator_version=version,
            hpc_db=cast(Any, None),
            job_monitor=cast(Any, None),
            random_string="abc1234",
            simulator_db=cast(Any, _NoImages()),
            environments_db=cast(Any, _NoArtifacts()),
        )
    assert [p.source_url for p in service.pulled] == [
        f"docker://ghcr.io/example/registry_env:{version.container_def_hash}"
    ]


@pytest.mark.asyncio
async def test_an_unlisted_simulator_is_a_bad_request(
    fastapi_app: FastAPI, local_base_url: str, tmp_path: Path
) -> None:
    omex = tmp_path / "experiment.omex"
    omex.write_bytes(b"not read: the simulator is refused first")
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url=local_base_url) as client:
        response = await client.post(
            "/simulation/run",
            params={"simulator": "docker.io/anything:latest"},
            files={"uploaded_file": ("experiment.omex", omex.read_bytes())},
        )
    assert response.status_code == 400
    assert "unknown simulator" in response.json()["detail"]


PDE = "local:viva_pde_particle.processes.fv_reaction_diffusion.FVReactionDiffusion"
UNREGISTERED = "local:numpy.Solver"  # a module under no registry entry


def _composite(path: Path, *addresses: str) -> Path:
    state = {f"p{i}": {"_type": "process", "address": a} for i, a in enumerate(addresses)}
    path.write_text(json.dumps({"state": state}))
    return path


@pytest.mark.asyncio
async def test_a_class_under_no_entry_is_not_sent_to_the_prebuilt_image_that_covers_the_rest(
    database_service: DatabaseServiceSQL, http_api_client: AsyncClient, tmp_path: Path
) -> None:
    """A run that names no environment, whose registered classes the prebuilt viva-pde-particle image covers, but that
    also names a class under no registry entry, is not inferred to that image. A prebuilt image is validated without
    the registry lookup, so the class would only fail at import on the cluster. It is refused with a 400 that names
    that class alone: listing the registered ones too would point at the environment they would run in."""
    from compose_api.api.routers import simulation as simulation_router

    await register_prebuilt(database_service, PREBUILT, IMAGE)
    try:
        covered = _composite(tmp_path / "covered.pbg", PDE)
        mixed = _composite(tmp_path / "mixed.pbg", PDE, UNREGISTERED)
        inferred = await simulation_router._inferred(covered, SimulationFileType.PBG, None, BackgroundTasks())
        assert inferred.simulator == PREBUILT  # control: with only registered classes, the image is still chosen

        response = await http_api_client.post(
            "/simulation/run", files={"uploaded_file": ("doc.pbg", mixed.read_bytes(), "application/json")}
        )
        assert response.status_code == 400
        assert [v["address"] for v in response.json()["detail"]["violations"]] == [UNREGISTERED]

        with override_settings(address_policy="warn"):  # tolerated: the shared environment, never the image
            inferred = await simulation_router._inferred(mixed, SimulationFileType.PBG, None, BackgroundTasks())
        assert inferred == simulation_router._Inferred()
    finally:
        await unregister_prebuilt(database_service, PREBUILT)


# under a registered package, but not a class the image has
ABSENT = "local:viva_pde_particle.processes.fv_reaction_diffusion.NotAClass"


@pytest.mark.asyncio
async def test_a_class_the_image_does_not_advertise_is_not_sent_to_it(
    database_service: DatabaseServiceSQL, http_api_client: AsyncClient, tmp_path: Path
) -> None:
    """A run that names no environment is inferred only to an environment whose image advertises every class it names
    (the interface manifest read back from the image). A class under a registered package that the image does not have
    is refused with a 400 naming it, not sent to the image to fail at import there."""
    from compose_api.api.routers import simulation as simulation_router

    version = await register_prebuilt(database_service, PREBUILT, IMAGE)
    components = [{"module": "viva_pde_particle.processes.fv_reaction_diffusion", "name": "FVReactionDiffusion"}]
    await database_service.get_environments_db().set_contents(version.database_id, None, {"components": components})
    try:
        listed = _composite(tmp_path / "listed.pbg", PDE)
        absent = _composite(tmp_path / "absent.pbg", PDE, ABSENT)
        inferred = await simulation_router._inferred(listed, SimulationFileType.PBG, None, BackgroundTasks())
        assert inferred.simulator == PREBUILT  # control: every class advertised, so the image is chosen

        response = await http_api_client.post(
            "/simulation/run", files={"uploaded_file": ("doc.pbg", absent.read_bytes(), "application/json")}
        )
        assert response.status_code == 400
        violations = response.json()["detail"]["violations"]
        assert [v["address"] for v in violations] == [ABSENT]
        assert PREBUILT in violations[0]["reason"]
    finally:
        await unregister_prebuilt(database_service, PREBUILT)
