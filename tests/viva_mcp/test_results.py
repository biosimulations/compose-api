"""A finished run's results, read through viva-mcp from this API's results archive.

The run is seeded as COMPLETED and its archive is written where ``DataServiceHpc`` (the production data service)
looks for it. The archive is laid out as a real run's: ``job_script`` zips the experiment's ``output/``, where the
SED-ML translator writes each report as ``reports/{model}/{report}.csv``. The report is BIOMD0000000012's recorded
COPASI table (1001 rows, 246 KB, far over viva-mcp's 64 KB inline budget, which is what walkthrough 0 tripped on);
``results.csv`` is a table with no time column. Every expected number is computed here from those same files.
"""

import csv
import io
import uuid
import zipfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastmcp.exceptions import ToolError

from compose_api.common.gateway.models import Namespace
from compose_api.common.hpc.models import SlurmJob
from compose_api.config import get_settings, override_settings
from compose_api.db.database_service import DatabaseService
from compose_api.dependencies import get_data_service, set_data_service
from compose_api.simulation.data_service import DataServiceHpc
from compose_api.simulation.hpc_utils import get_internal_experiment_dir
from compose_api.simulation.models import JobStatus, JobType, SimulationRequest, SimulatorVersion
from tests.fixtures.viva_mcp_fixtures import PUBLIC_URL, VivaMcp, needs_viva_mcp

pytestmark = [needs_viva_mcp, pytest.mark.asyncio]

Start = Callable[..., Awaitable[VivaMcp]]

RESOURCES = Path(__file__).resolve().parents[1]
REPORT_NAME = "reports/BIOMD0000000012_url/report.csv"
REPORT = (RESOURCES / "resources" / "BIOMD0000000012.csv").read_text()
NO_TIME = (RESOURCES / "fixtures" / "resources" / "report.csv").read_text()
INLINE_BUDGET = 64 * 1024  # viva-mcp's default VIVA_MCP_INLINE_MAX_BYTES, which production keeps


def _columns(text: str) -> tuple[list[str], list[list[str]]]:
    header, *rows = list(csv.reader(io.StringIO(text)))
    return header, [r for r in rows if r]


@pytest_asyncio.fixture
async def finished_run(
    database_service: DatabaseService,
    simulation_request: SimulationRequest,
    simulator: SimulatorVersion,
    tmp_path: Path,
) -> AsyncGenerator[int]:
    """A public run, COMPLETED, whose results archive holds the report, ``results.csv`` and a log."""
    experiment_id = f"viva-mcp-results-{uuid.uuid4().hex[:8]}"
    sims, hpc = database_service.get_simulator_db(), database_service.get_hpc_db()
    simulation = await sims.insert_simulation(simulation_request, experiment_id, simulator)
    run = await hpc.insert_hpcrun(4242, JobType.SIMULATION, simulation.database_id, experiment_id)
    saved = get_data_service()
    try:
        await hpc.update_hpcrun_status(
            run.database_id,
            SlurmJob(job_id=4242, name=experiment_id, account="a", user_name="u", job_state=JobStatus.COMPLETED),
        )
        set_data_service(DataServiceHpc())
        with override_settings(internal_mount_dir=str(tmp_path / "mount")):
            directory = get_internal_experiment_dir(experiment_id, Namespace(get_settings().namespace))
            directory.mkdir(parents=True)
            with zipfile.ZipFile(directory / "results.zip", "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(REPORT_NAME, REPORT)
                archive.writestr("results.csv", NO_TIME)
                archive.writestr("log.txt", "finished\n")
            yield simulation.database_id
    finally:
        set_data_service(saved)
        await hpc.delete_hpcrun(run.database_id)
        await sims.delete_simulation(simulation.database_id)


async def _call(server: VivaMcp, tool: str, **arguments: Any) -> dict[str, Any]:
    async with server.client() as c:
        data: dict[str, Any] = (await c.call_tool(tool, arguments)).structured_content or {}
        return data


async def test_status_reads_this_apis_completed_run(viva_mcp: Start, finished_run: int) -> None:
    """Falsifies: viva-mcp misreads this API's status record, so a caller polls a finished run forever."""
    shown = await _call(await viva_mcp(), "simulation_status", simulation_id=finished_run)
    assert "completed" in str(shown["status"]).lower()


async def test_fetch_results_lists_the_archive_and_sends_the_large_table_to_read_results_table(
    viva_mcp: Start, finished_run: int, http_api_client: httpx.AsyncClient
) -> None:
    """Falsifies: walkthrough 0's Step 6 again: a table over the budget is sent cut off, or without a way to its
    numbers; or the download link names a route or host this API doesn't serve the archive at."""
    shown = await _call(await viva_mcp(), "fetch_results", simulation_id=finished_run)
    files = {f["name"]: f for f in shown["files"]}

    assert [f["name"] for f in shown["files"]] == ["log.txt", "results.csv", REPORT_NAME]  # smallest first
    assert files[REPORT_NAME]["bytes"] == len(REPORT.encode()) and files[REPORT_NAME].get("truncated") is True
    assert "content" not in files[REPORT_NAME]
    assert files["results.csv"]["content"] == NO_TIME and files["log.txt"]["content"] == "finished\n"
    assert "read_results_table" in shown["hint"]
    assert shown["download_url"].startswith(PUBLIC_URL)
    linked = await http_api_client.get(shown["download_url"].removeprefix(PUBLIC_URL))
    assert linked.status_code == 200, "the link names a route this API doesn't serve"
    with zipfile.ZipFile(io.BytesIO(linked.content)) as archive:
        assert sorted(archive.namelist()) == sorted(files)


async def test_read_results_table_returns_the_reports_numbers_computed_on_every_row(
    viva_mcp: Start, finished_run: int
) -> None:
    """Falsifies: the report's statistics come from the thinned rows rather than all of them, a value is altered,
    or the answer outgrows the budget a caller's context can take."""
    header, rows = _columns(REPORT)
    shown = await _call(await viva_mcp(), "read_results_table", simulation_id=finished_run)

    assert shown["file"] == REPORT_NAME and shown["rows_total"] == len(rows) and shown["rows_skipped"] == 0
    assert 2 <= shown["rows_returned"] < len(rows)
    for i, name in enumerate(header[1:7], start=1):  # the six species; the rest are constant parameters
        values = [float(r[i]) for r in rows]
        stats = shown["stats"][name]
        assert (stats["min"], stats["max"]) == (min(values), max(values))
        assert (stats["first"], stats["last"]) == (values[0], values[-1])
        assert stats["max_at"] == float(rows[values.index(max(values))][0])
    assert set(shown["constants"]) == {h for i, h in enumerate(header) if len({r[i] for r in rows}) == 1}

    sent_header, sent = _columns(shown["content"])
    assert sent_header[0] == "Time" and sent[-1] == [rows[-1][header.index(h)] for h in sent_header]
    assert all(row in [[r[header.index(h)] for h in sent_header] for r in rows] for row in sent)  # values unaltered
    assert len(str(shown).encode()) < INLINE_BUDGET * 1.1


async def test_read_results_table_takes_named_columns_and_numbers_a_table_without_time(
    viva_mcp: Start, finished_run: int
) -> None:
    """Falsifies: a caller can't pick a table or its columns, or a table without a time column loses rows' place."""
    header, rows = _columns(NO_TIME)
    shown = await _call(
        await viva_mcp(), "read_results_table", simulation_id=finished_run, file="results.csv", columns=["PX", "Y"]
    )
    sent_header, sent = _columns(shown["content"])
    assert sent_header == ["row", "PX", "Y"]
    assert all(r[1:] == [rows[int(r[0])][header.index("PX")], rows[int(r[0])][header.index("Y")]] for r in sent)
    assert [t["name"] for t in shown["tables"]] == [REPORT_NAME, "results.csv"]


async def test_results_of_a_run_this_api_does_not_have_are_refused_with_its_reason(
    viva_mcp: Start, finished_run: int
) -> None:
    """Falsifies: viva-mcp reports an absent run's results as empty instead of passing on this API's 404.

    viva-mcp names the route and status, not this API's own reason (it adds those only to a 400 or 422)."""
    async with (await viva_mcp()).client() as c:
        for tool in ("fetch_results", "read_results_table"):
            with pytest.raises(ToolError, match=r"GET /results/simulation/results/file \(HTTP 404\)"):
                await c.call_tool(tool, {"simulation_id": finished_run + 10_000})


@pytest.mark.xfail(
    strict=True,
    reason="viva-mcp gap: a 404 reaches the caller as the route and status only; this API's reason (which names the "
    "run) is added only to a 400 or 422. Passes, and so fails here, once viva-mcp passes 404 reasons on.",
)
async def test_an_absent_runs_refusal_carries_this_apis_reason(viva_mcp: Start, finished_run: int) -> None:
    """Falsifies: a caller asking for a run that doesn't exist is told which run, in this API's words."""
    absent = finished_run + 10_000
    async with (await viva_mcp()).client() as c:
        with pytest.raises(ToolError) as refused:
            await c.call_tool("fetch_results", {"simulation_id": absent})
    assert str(absent) in str(refused.value)
