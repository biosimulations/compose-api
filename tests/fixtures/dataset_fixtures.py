"""A run with datasets, registered by the real ingester from its event files (docs/plan-observability.md O5-O8):
private to ``ALICE``, with a CSV, a results bundle and records the ingester must refuse. Used by the dataset route
tests and the viva-mcp tests."""

import hashlib
import json
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio

from compose_api.api.main import app
from compose_api.api.routers import datasets as datasets_router
from compose_api.authorization import get_caller
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.observability.identity import job_span_id
from compose_api.observability.ingest import EventIngester
from compose_api.simulation.models import JobType, SimulationRequest, SimulatorVersion, Visibility
from tests.api.test_authorization import ALICE

CORRELATION = "simulation-datasets1"
CSV = b"time,a\n0,1\n1,2\n"
MANIFEST = '{"vcell_fenics": {"status": "completed"}}'
CHUNK = bytes(range(64))


def _artifact(trace: str, seq: int, component: str, **payload: object) -> str:
    record = {"v": 1, "ts": "2026-10-07T12:00:00.000Z", "seq": seq, "source": component, "component": component}
    record.update(event="artifact.written", level="info", trace_id=trace, span_id=job_span_id(CORRELATION))
    return json.dumps({**record, "payload": payload}) + "\n"


@pytest_asyncio.fixture
async def ingested(
    database_service: DatabaseServiceSQL,
    simulation_request: SimulationRequest,
    simulator: SimulatorVersion,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[int, Path]]:
    sim_db, hpc_db = database_service.get_simulator_db(), database_service.get_hpc_db()
    sim = await sim_db.insert_simulation(
        sim_request=simulation_request,
        experiment_id="exp-datasets",
        simulator_version=simulator,
        owner_sub=ALICE.subject,
        visibility=Visibility.PRIVATE,
    )
    run = await hpc_db.insert_hpcrun(
        slurmjobid=9101, job_type=JobType.SIMULATION, ref_id=sim.database_id, correlation_id=CORRELATION
    )
    experiment = tmp_path / "exp-datasets"
    (experiment / "output").mkdir(parents=True)
    (experiment / "output" / "a.csv").write_bytes(CSV)
    bundle = experiment / "output" / "run.fenics"  # a results bundle: a zarr store, one dataset read file by file
    (bundle / "u").mkdir(parents=True)
    (bundle / ".zattrs").write_text(MANIFEST)
    (bundle / "u" / "0.0").write_bytes(CHUNK)
    (bundle / "escape").symlink_to(tmp_path)  # leaves the bundle: must never be served
    (experiment / "events").mkdir()
    trace = run.trace_id or ""
    digest = hashlib.sha256(CSV).hexdigest()
    (experiment / "events" / "job.jsonl").write_text(
        _artifact(trace, 1, "compose_api.job", uri="output/a.csv", bytes=len(CSV), sha256=digest)
        + _artifact(trace, 2, "compose_api.job", uri="output/gone.csv", bytes=3)
        + _artifact(trace, 3, "compose_api.job", uri="output/run.fenics", bytes=len(MANIFEST) + len(CHUNK))
    )
    (experiment / "events" / "engine.jsonl").write_text(
        _artifact(trace, 1, "process_bigraph", uri="/experiment/output/a.csv", kind="species", name="Species")
        + _artifact(trace, 2, "process_bigraph", uri="/etc/passwd")  # outside the experiment: never registered
    )
    await EventIngester(database_service, lambda e: tmp_path / e).ingest_once()
    monkeypatch.setattr(datasets_router, "get_internal_experiment_dir", lambda e, ns: tmp_path / e)
    yield sim.database_id, experiment
    app.dependency_overrides.pop(get_caller, None)
    await hpc_db.delete_hpcrun(run.database_id)
    await sim_db.delete_simulation(sim.database_id)
