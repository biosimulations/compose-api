"""The runner composed images run documents with: runtime contract 2 (docs/plan-environment-composition.md, step 2).

It is run here as the image runs it, as a script in a subprocess, on this environment's process-bigraph (the dev
group's, the release composed environments install) and, when uv can fetch it, on that release with events written."""

import asyncio
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from compose_api.common.hpc.slurm_service import SlurmService
from compose_api.environments import runner
from compose_api.registry.environments import load_environments
from compose_api.simulation.hpc_utils import get_slurm_sim_experiment_dir, get_slurm_sim_log_file
from compose_api.simulation.job_script import SimulationJob, simulation_job_script
from tests.fixtures.slurm_fixtures_backend import SlurmBackend
from tests.observability.test_job_script_slurm import _ended

RUNNER = Path(runner.__file__)

COUNTER = """\
from pathlib import Path

from process_bigraph import Process


class Counter(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        rate = float(Path(self.config["data"]).read_text()) if self.config["data"] else self.config["rate"]
        return {"count": rate * interval}
"""


def _document(data: str = "") -> dict[str, object]:
    return {
        "count": 0.0,
        "counter": {
            "_type": "process", "address": "local:!counter_mod.Counter", "config": {"rate": 2.0, "data": data},
            "interval": 1.0, "inputs": {"count": ["count"]}, "outputs": {"count": ["count"]},
        },
        "emitter": {
            "_type": "step", "address": "local:RAMEmitter",
            "config": {"emit": {"count": "float", "global_time": "float"}},
            "inputs": {"count": ["count"], "global_time": ["global_time"]},
        },
    }  # fmt: skip


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    (tmp_path / "counter_mod.py").write_text(COUNTER)
    return tmp_path


def _run(python: list[str], workdir: Path, *args: str, env: dict[str, str] | None = None) -> None:
    result = subprocess.run(  # noqa: S603 the runner, as an image runs it
        [*python, str(RUNNER), *args], cwd=workdir, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": str(workdir), **(env or {})},
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-2000:]


def _counts(output: Path) -> list[float]:
    (results,) = output.glob("results_*.pber")
    return [row["count"] for row in json.loads(results.read_text())["emitter"]]


def test_a_document_runs_for_the_interval_and_its_results_and_state_are_written(workdir: Path) -> None:
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document()}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "3")
    assert _counts(workdir / "out") == [0.0, 2.0, 4.0, 6.0]
    assert len(list((workdir / "out").glob("state_*.pbg"))) == 1  # the final state, as pbest saved it


def test_an_archive_runs_with_its_files_found_and_without_the_subcommand(workdir: Path) -> None:
    """pbest's command line had no subcommand, and a document names the archive's files by name alone: they are made
    absolute where the archive is unpacked. A document without `state` is taken to be the state."""
    with zipfile.ZipFile(workdir / "experiment.omex", "w") as archive:
        archive.writestr("experiment.pbg", json.dumps(_document(data="rate.txt")))
        archive.writestr("rate.txt", "5")
    _run([sys.executable], workdir, "experiment.omex", "-o", "out", "-n", "2")
    assert _counts(workdir / "out") == [0.0, 5.0, 10.0]
    assert (workdir / "out" / "rate.txt").read_text() == "5"  # the working directory is kept, as pbest kept it


LOOKS_IN_ITS_RESULTS_DIRECTORY = """\
import os
from pathlib import Path

from process_bigraph import Process


class Looker(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        results = Path(os.environ["PBG_RESULTS_DIR"])
        seen = results / "seen.txt"
        if not seen.exists():
            seen.write_text(",".join(sorted(str(p.relative_to(results)) for p in results.rglob("*"))))
        return {"count": interval}
"""


def test_a_file_an_archive_carries_is_not_in_the_results_directory_a_component_reads_back(workdir: Path) -> None:
    """A component may read back what it finds in the sweep it writes under PBG_RESULTS_DIR, so that directory is
    what the run wrote and nothing else: it starts empty, whatever the archive holds (the archive is unpacked into the
    working directory), and what the run writes in it still reaches the output beside the archive's own files."""
    (workdir / "looker_mod.py").write_text(LOOKS_IN_ITS_RESULTS_DIRECTORY)
    text = json.dumps({"state": _document()}).replace("counter_mod.Counter", "looker_mod.Looker")
    with zipfile.ZipFile(workdir / "experiment.omex", "w") as archive:
        archive.writestr("experiment.pbg", text)
        archive.writestr("sweep/earlier.txt", "kept in the output")
        archive.writestr("../results/traversal.txt", "an archive's path does not reach the results directory either")
    _run([sys.executable], workdir, "experiment.omex", "-o", "out", "-n", "1")
    assert (workdir / "out" / "seen.txt").read_text() == ""  # written by the component, empty when it first looked
    assert (workdir / "out" / "sweep" / "earlier.txt").read_text() == "kept in the output"


def test_a_document_is_found_by_name_without_partial_replacements(tmp_path: Path) -> None:
    with zipfile.ZipFile(tmp_path / "a.omex", "w") as archive:
        archive.writestr("a.pbg", json.dumps({"state": {"x": "model.xml", "y": "big-model.xml"}}))
        archive.writestr("model.xml", "")
        archive.writestr("big-model.xml", "")
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    state = runner.load_document(tmp_path / "a.omex", unpacked)["state"]
    assert state == {"x": str(unpacked / "model.xml"), "y": str(unpacked / "big-model.xml")}
    with pytest.raises(ValueError, match=r"expected an \.omex or a \.pbg"):
        runner.load_document(tmp_path / "a.sedml", unpacked)


ENV_AT_IMPORT = """\
import os

from process_bigraph import Process

RATE = float(os.environ.get("SWEEP_RATE", "1.0"))  # read when imported, as v2ecoli's DnaA switches are


class Counter(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        return {"count": RATE * interval}
"""


def test_a_documents_environment_reaches_a_model_that_reads_it_when_imported(workdir: Path) -> None:
    """The model is imported by the run, after the runner applied the document's `environment`: a component that reads
    its settings from environment variables (v2ecoli) gets them with no other way to pass them."""
    (workdir / "counter_mod.py").write_text(ENV_AT_IMPORT)
    document = {"state": _document(), "environment": {"SWEEP_RATE": 3.0}}
    (workdir / "doc.pbg").write_text(json.dumps(document))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "2", env={runner.ENV_PREFIXES_ENV: "SWEEP_"})
    assert _counts(workdir / "out") == [0.0, 3.0, 6.0]
    (state_file,) = (workdir / "out").glob("state_*.pbg")
    assert "environment" not in json.loads(state_file.read_text())  # the mapping is the run's, not part of the model


WRITES_A_SWEEP = """\
import os
from pathlib import Path

from process_bigraph import Process


class Counter(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        sweep = Path(os.environ["PBG_RESULTS_DIR"]) / "sweep"
        sweep.mkdir(exist_ok=True)
        (sweep / "part.txt").write_text("rows")
        return {"count": 1.0}
"""


def test_a_component_that_writes_a_sweep_under_the_results_directory_has_it_in_the_output(workdir: Path) -> None:
    """v2ecoli's batch step writes its sweep under PBG_RESULTS_DIR, a folder of its own beside the working directory:
    what is written there is copied into the output, so it is a dataset of the run."""
    (workdir / "counter_mod.py").write_text(WRITES_A_SWEEP)
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document()}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "1")
    assert (workdir / "out" / "sweep" / "part.txt").read_text() == "rows"


def test_a_documents_environment_outside_the_declared_prefixes_fails_the_run(workdir: Path) -> None:
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document(), "environment": {"LD_PRELOAD": "x"}}))
    result = subprocess.run(  # noqa: S603 the runner, as an image runs it
        [sys.executable, str(RUNNER), "run", "doc.pbg", "-o", "out", "-n", "1"], cwd=workdir, capture_output=True,
        text=True, check=False, env={**os.environ, "PYTHONPATH": str(workdir), runner.ENV_PREFIXES_ENV: "SWEEP_"},
    )  # fmt: skip
    assert result.returncode != 0
    assert "LD_PRELOAD is not allowed" in result.stderr
    assert not list((workdir / "out").glob("*"))  # refused before anything ran: no results, no state


def test_apply_environment_takes_declared_names_in_the_forms_components_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(runner.ENV_PREFIXES_ENV, "V2ECOLI_DNAA_, RIDA_")
    target: dict[str, str] = {}
    document: dict[str, Any] = {
        "state": {},
        "environment": {"V2ECOLI_DNAA_WIRING": True, "V2ECOLI_DNAA_RIDA": False, "RIDA_RATE_PER_MIN": 20.0, "X": None},
    }
    with pytest.raises(ValueError, match="X is not allowed"):
        runner.apply_environment(document, target)
    assert target == {}  # nothing half applied
    document = {
        "state": {},
        "environment": {
            "V2ECOLI_DNAA_WIRING": True,
            "V2ECOLI_DNAA_RIDA": False,
            "RIDA_RATE_PER_MIN": 20.0,
            "V2ECOLI_DNAA_KD": "3",
        },
    }
    runner.apply_environment(document, target)
    assert target == {
        "V2ECOLI_DNAA_WIRING": "1", "V2ECOLI_DNAA_RIDA": "0", "RIDA_RATE_PER_MIN": "20.0", "V2ECOLI_DNAA_KD": "3",
    }  # fmt: skip
    assert "environment" not in document


@pytest.mark.parametrize(
    ("declared", "mapping", "message"),
    [
        ("", {"RIDA_X": "1"}, "not allowed in this environment \\(prefixes: none\\)"),
        ("RIDA_", {"rida_x": "1"}, "not an upper-case variable name"),
        ("RIDA_", {"RIDA_X": [1]}, "must be a string, number or boolean"),
        ("RIDA_", ["RIDA_X"], "must be a mapping"),
        ("V2ECOLI_DNAA_", {"V2ECOLI_TRUST_DOCUMENT_FILES": "1"}, "V2ECOLI_TRUST_DOCUMENT_FILES is not allowed"),
    ],
)
def test_apply_environment_refuses_what_an_image_did_not_declare(
    monkeypatch: pytest.MonkeyPatch, declared: str, mapping: object, message: str
) -> None:
    monkeypatch.setenv(runner.ENV_PREFIXES_ENV, declared)
    target: dict[str, str] = {}
    with pytest.raises((ValueError, TypeError), match=message):
        runner.apply_environment({"state": {}, "environment": mapping}, target)
    assert target == {}


def test_a_document_without_an_environment_changes_nothing() -> None:
    target: dict[str, str] = {}
    runner.apply_environment({"state": {}}, target)
    assert target == {}


def test_type_tables_are_registered_from_the_environment(tmp_path: Path) -> None:
    """In a subprocess: building a core discovers every installed package, which in a composed image includes
    pbsim-common's COPASI, which sets the process's locale to C (and would set this process's reads to ASCII)."""
    (tmp_path / "runner_types.py").write_text('standard_types = {"pair_of_floats": {"a": "float", "b": "float"}}\n')
    check = "import runner; assert 'pair_of_floats' in runner.build_core().registry"
    result = subprocess.run(  # noqa: S603 the runner's own function, in a process of its own
        [sys.executable, "-c", check], cwd=tmp_path, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": f"{tmp_path}:{RUNNER.parent}", runner.TYPES_ENV: "runner_types"},
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-2000:]


def _prime(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    """`runner.prime_discovery` as the image's build runs it, with a tree of its own as the installed one (this
    environment's sources are left alone): the result, and a source in that tree with a sub-second mtime."""
    source = tmp_path / "installed" / "module.py"
    source.parent.mkdir()
    source.write_text("x = 1\n")
    os.utime(source, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    (source.parent / "dangling.py").symlink_to(tmp_path / "nowhere.py")
    script = "import sys, runner; sys.prefix = sys.argv[1]; sys.exit(runner.main(['prime-discovery']))"
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script, str(source.parent)], cwd=RUNNER.parent, capture_output=True, text=True,
        check=False, env={**os.environ, "BIGRAPH_SCHEMA_CACHE_DIR": str(tmp_path / "cache"), **env},
    )  # fmt: skip
    return result, source


def test_priming_writes_an_index_another_user_reads_from_sources_with_whole_second_mtimes(tmp_path: Path) -> None:
    """A SIF keeps whole seconds, and bigraph-schema's index is keyed on source mtimes; the run that reads it is not
    the user that wrote it, and has a $HOME of its own."""
    result, source = _prime(tmp_path)
    assert result.returncode == 0, result.stderr[-2000:]
    assert source.stat().st_mtime_ns == 1_700_000_000_000_000_000
    (index,) = (tmp_path / "cache").glob("index-*.json")
    assert index.stat().st_mode & 0o777 == 0o644 and index.parent.stat().st_mode & 0o777 == 0o755

    before = (index.read_bytes(), index.stat().st_mtime_ns)
    home = tmp_path / "another-home"
    home.mkdir()
    later = subprocess.run(
        [sys.executable, "-c", "import runner; runner.build_core()"], cwd=RUNNER.parent, capture_output=True,
        text=True, check=False,
        env={**os.environ, "HOME": str(home), "BIGRAPH_SCHEMA_CACHE_DIR": str(index.parent)},
    )  # fmt: skip
    assert later.returncode == 0, later.stderr[-2000:]
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_priming_that_writes_no_index_fails(tmp_path: Path) -> None:
    result, _ = _prime(tmp_path, BIGRAPH_SCHEMA_DISCOVERY_CACHE="0")
    assert result.returncode != 0 and "wrote no module index" in result.stderr


TABLE = """\
import pandas as pd
from process_bigraph import Process


class Table(Process):
    def outputs(self):
        return {"table": "node"}

    def update(self, state, interval):
        return {"table": pd.DataFrame({"x": [1.0, 2.0], "n": [3, 4]}, index=[7, 9])}
"""


def test_a_dataframe_in_the_results_is_written_as_its_columns(workdir: Path) -> None:
    """vivarium-tyssue's tissue state is pandas DataFrames: written as ``{column: [values]}``, the shape its solver
    starts from, where `json.dumps` failed the run after it had finished."""
    pytest.importorskip("pandas")
    (workdir / "table_mod.py").write_text(TABLE)
    document = {
        "table_process": {
            "_type": "process", "address": "local:!table_mod.Table", "config": {}, "interval": 1.0,
            "inputs": {}, "outputs": {"table": ["table"]},
        },
        "emitter": {
            "_type": "step", "address": "local:RAMEmitter", "config": {"emit": {"table": "node"}},
            "inputs": {"table": ["table"]},
        },
    }  # fmt: skip
    (workdir / "doc.pbg").write_text(json.dumps({"state": document}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "2")
    (results,) = (workdir / "out").glob("results_*.pber")
    assert json.loads(results.read_text())["emitter"][-1]["table"] == {"x": [1.0, 2.0], "n": [3, 4]}


def _core() -> dict[str, str]:
    composition = load_environments().composition
    assert composition is not None
    return composition.core


def test_the_runners_tests_run_on_the_engine_composed_images_install() -> None:
    """pyproject's dev pins of the engine are the composed core (environments.yaml), so the tests here exercise the
    runner on what every composed image runs it on."""
    assert {name: importlib.metadata.version(name) for name in _core()} == _core()


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to fetch the composed environments' engine")
def test_on_a_current_engine_the_run_is_a_span_and_its_results_an_artifact(workdir: Path) -> None:
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document()}))
    events = workdir / "engine.jsonl"
    uv = [
        shutil.which("uv") or "uv", "run", "-q", "--isolated", "--no-project", "--python", "3.12",
        *[arg for name, version in sorted(_core().items()) for arg in ("--with", f"{name}=={version}")], "python",
    ]  # fmt: skip
    _run(uv, workdir, "run", "doc.pbg", "-o", "out", "-n", "3", env={"PBG_EVENT_SINKS": f"file:{events}"})
    assert _counts(workdir / "out") == [0.0, 2.0, 4.0, 6.0]
    written = [json.loads(line) for line in events.read_text().splitlines()]
    (artifact,) = [e for e in written if e["event"] == "artifact.written"]
    assert artifact["payload"]["kind"] == "results" and artifact["payload"]["sha256"]
    assert artifact["payload"]["name"].startswith("results_")
    assert any(e["event"] == "span.start" and e["payload"]["name"] == "task" for e in written)


# Checkpoints (COMPOSE_CHECKPOINT_SECONDS): what a stopped run keeps.

SLOW = """\
import time
from pathlib import Path

from process_bigraph import Process


class Slow(Process):
    '''Adds 1 to each of `width` values a step, pausing inside the update; writes the number of updates to `steps`.'''

    config_schema = {"pause": "float", "steps": "string", "fork_at": "integer"}

    def initialize(self, config):
        self.count = 0

    def inputs(self):
        return {"values": "map[float]"}

    def outputs(self):
        return {"values": "map[float]"}

    def update(self, state, interval):
        time.sleep(self.config["pause"])
        self.count += 1
        if self.count == self.config["fork_at"]:  # a worker process, stopped as multiprocessing stops one: SIGTERM
            import multiprocessing

            worker = multiprocessing.get_context("fork").Process(target=time.sleep, args=(60,))
            worker.start()
            time.sleep(0.2)
            worker.terminate()
            worker.join()
            Path(self.config["steps"]).with_name("forked").write_text(str(worker.exitcode))
        if self.config["steps"]:
            Path(self.config["steps"]).write_text(str(self.count))
        return {"values": {key: 1.0 for key in state["values"]}}
"""


def _slow_state(steps: str, width: int, pause: float, fork_at: int = 0) -> dict[str, Any]:
    return {
        "values": {f"x{i}": 0.0 for i in range(width)},
        "slow": {
            "_type": "process", "address": "local:!slow_mod.Slow",
            "config": {"pause": pause, "steps": steps, "fork_at": fork_at},
            "interval": 1.0, "inputs": {"values": ["values"]}, "outputs": {"values": ["values"]},
        },
        "emitter": {
            "_type": "step", "address": "local:RAMEmitter",
            "config": {"emit": {"values": "map[float]", "global_time": "float"}},
            "inputs": {"values": ["values"], "global_time": ["global_time"]},
        },
    }  # fmt: skip


def _slow_document(workdir: Path, width: int, pause: float, fork_at: int = 0) -> Path:
    (workdir / "slow_mod.py").write_text(SLOW)
    path = workdir / "slow.pbg"
    path.write_text(json.dumps({"state": _slow_state(str(workdir / "steps"), width, pause, fork_at)}))
    return path


def _start(workdir: Path, interval: int, checkpoint: str | None) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": str(workdir)}
    env.pop(runner.CHECKPOINT_ENV, None)
    if checkpoint is not None:
        env[runner.CHECKPOINT_ENV] = checkpoint
    return subprocess.Popen(  # noqa: S603 the runner, as an image runs it
        [sys.executable, str(RUNNER), "run", "slow.pbg", "-o", "out", "-n", str(interval)],
        cwd=workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip


def _until(condition: Callable[[], bool], what: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


def _steps(workdir: Path) -> int:
    text = (workdir / "steps").read_text() if (workdir / "steps").exists() else ""
    return int(text) if text else 0


def _rows(output: Path) -> list[dict[str, Any]]:
    (results,) = output.glob("results_*.pber")
    rows: list[dict[str, Any]] = json.loads(results.read_text())["emitter"]
    return rows


def _assert_whole(rows: list[dict[str, Any]], width: int) -> None:
    """Row k is the state after k steps: every value k, at time k."""
    for k, row in enumerate(rows):
        assert row["global_time"] == k
        assert row["values"] == {f"x{i}": float(k) for i in range(width)}, f"row {k} is not whole"


def test_a_stopped_run_keeps_its_rows_so_far_when_checkpoints_are_on(workdir: Path) -> None:
    """SIGTERM (a time limit, scancel) writes the rows so far and exits 143; the hour between writes never passes."""
    _slow_document(workdir, width=3, pause=0.05)
    process = _start(workdir, interval=1000, checkpoint="3600")
    _until(lambda: _steps(workdir) >= 5, "five steps")
    process.terminate()
    assert process.wait(timeout=60) == 143, process.stderr.read() if process.stderr else ""
    rows = _rows(workdir / "out")
    assert len(rows) >= 5
    _assert_whole(rows, width=3)
    assert not list((workdir / "out").glob(".*.part"))  # the write finished before the exit


def test_a_second_sigterm_during_the_write_lets_it_finish(workdir: Path) -> None:
    """scancel and then the time limit, or a signal sent twice: the second SIGTERM lands while the first one's write of
    100 rows of 20,000 values is under way. The write finishes, whole, and the runner exits 143; a handler run again
    would wait forever on the lock its own write holds."""
    width = 20000
    _slow_document(workdir, width=width, pause=0.0)
    process = _start(workdir, interval=100000, checkpoint="3600")
    try:
        _until(lambda: _steps(workdir) >= 100, "100 steps")
        process.terminate()
        time.sleep(0.05)
        process.terminate()
        assert process.wait(timeout=30) == 143
    finally:
        process.kill()
    rows = _rows(workdir / "out")
    assert len(rows) >= 100
    _assert_whole(rows, width=width)


def test_a_forked_worker_stopped_with_sigterm_writes_nothing(workdir: Path) -> None:
    """A worker forked from the run inherits its signal handlers, and multiprocessing stops one with SIGTERM (as
    leaving a Pool does): the worker ends as it would have without checkpoints, killed by the signal, and only the
    run's own handler writes the file, never a worker from its stale copy of the rows."""
    _slow_document(workdir, width=3, pause=0.05, fork_at=5)
    process = _start(workdir, interval=1000, checkpoint="3600")
    try:
        _until(lambda: (workdir / "forked").exists() and (workdir / "forked").read_text() != "", "the worker's end")
        assert (workdir / "forked").read_text() == str(-signal.SIGTERM)
        assert not list((workdir / "out").glob("results_*.pber")), "a worker wrote the run's results"
        process.terminate()
        assert process.wait(timeout=60) == 143
    finally:
        process.kill()
    rows = _rows(workdir / "out")
    assert len(rows) >= 5
    _assert_whole(rows, width=3)


def test_a_run_killed_outright_keeps_the_last_periodic_write(workdir: Path) -> None:
    """SIGKILL, as an out-of-memory kill or SLURM after KillWait, runs no handler: the last periodic write is kept."""
    _slow_document(workdir, width=3, pause=0.05)
    process = _start(workdir, interval=1000, checkpoint="0.2")
    output = workdir / "out"
    _until(lambda: any(output.glob("results_*.pber")) and len(_rows(output)) >= 3, "a write of three rows")
    process.kill()
    process.wait(timeout=60)
    _assert_whole(_rows(output), width=3)


@pytest.mark.parametrize("checkpoint", [None, "0"])  # unset, and the 0 compose-api's job sends when off
def test_without_checkpoints_a_stopped_run_keeps_nothing_as_before(workdir: Path, checkpoint: str | None) -> None:
    """Off: no thread and no handler, so SIGTERM ends the runner as it always did, before anything is written."""
    _slow_document(workdir, width=3, pause=0.05)
    process = _start(workdir, interval=1000, checkpoint=checkpoint)
    _until(lambda: _steps(workdir) >= 5, "five steps")
    process.terminate()
    assert process.wait(timeout=60) == -signal.SIGTERM
    assert not list((workdir / "out").iterdir())


def _finished(workdir: Path, checkpoint: str | None) -> bytes:
    """The results file of a 40-step run, which must see a write while it runs when checkpoints are on."""
    workdir.mkdir()
    _slow_document(workdir, width=3, pause=0.02)
    process, output = _start(workdir, interval=40, checkpoint=checkpoint), workdir / "out"
    if checkpoint is not None:
        _until(lambda: any(output.glob("results_*.pber")) and process.poll() is None, "a write while the run runs")
    assert process.wait(timeout=120) == 0, process.stderr.read() if process.stderr else ""
    assert not list(output.glob(".*.part"))
    (results,) = output.glob("results_*.pber")
    return results.read_bytes()


def test_a_finished_runs_results_are_the_same_with_checkpoints_on(tmp_path: Path) -> None:
    """The finished run replaces the rows written while it ran with its whole results, byte for byte what it writes
    without checkpoints, in one results file."""
    without = _finished(tmp_path / "without", checkpoint=None)
    assert _finished(tmp_path / "with", checkpoint="0.05") == without
    assert len(json.loads(without)["emitter"]) == 41


def test_every_row_written_while_a_process_is_mid_update_is_whole(workdir: Path) -> None:
    """Writes every 10 ms while the process's update makes 20,000 values and while they are applied one by one: every
    write read here holds only whole rows, because a row is the emitter's copy of the state, made after the step's
    updates are applied. A write that read the state itself fails here (at 20,000; at 5,000 the apply is too quick to
    catch)."""
    width = 20000
    _slow_document(workdir, width=width, pause=0.0)
    process = _start(workdir, interval=40, checkpoint="0.01")
    output, seen = workdir / "out", set()
    while process.poll() is None:
        if any(output.glob("results_*.pber")):
            rows = _rows(output)
            _assert_whole(rows, width=width)
            seen.add(len(rows))
    assert process.returncode == 0, process.stderr.read() if process.stderr else ""
    assert len(seen) >= 10  # read while the run grew
    _assert_whole(_rows(output), width=width)


async def _running(slurm_service: SlurmService, job_id: int) -> None:
    deadline = time.monotonic() + 300
    while True:
        jobs = await slurm_service.get_job_status_sacct(job_ids=[job_id])
        if jobs and jobs[0].job_state.split()[0] == "RUNNING":
            return
        assert time.monotonic() < deadline, f"job {job_id} never ran: {jobs}"
        await asyncio.sleep(2)


# The runner in an image on the composed core, run the way every composed image runs it: bash execs python, so under
# --compat (its own PID namespace, no init) the runner is the container's PID 1.
IMAGE = """\
Bootstrap: docker
From: python:3.12-slim

%files
    {files}/runner.py /opt/compose-api/runner.py
    {files}/slow_mod.py /opt/compose-api/slow_mod.py

%post
    pip install --no-cache-dir {pins}

%environment
    export PYTHONPATH=/opt/compose-api

%runscript
exec /bin/bash -c 'exec python /opt/compose-api/runner.py "$@"' runner "$@"
"""


@pytest.mark.slurm
@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["time limit", "scancel", "batch shell only"])
async def test_a_run_stopped_by_slurm_keeps_its_rows_so_far(
    slurm_backend: SlurmBackend, slurm_service: SlurmService, stop: str
) -> None:
    """The real job script and the runner in a --compat container, stopped three ways.

    - **At a one-minute time limit**, with writes an hour apart, so only SIGTERM can write the rows: they show that it
      reaches the container's PID 1 and its handler, and, whole, that the write finished before SLURM's SIGKILL,
      KillWait later.
    - **Cancelled as compose-api cancels a run** (``SlurmService.cancel_job``, a plain ``scancel``), with a periodic
      write before the stop. Here a plain scancel signals every process of the job.
    - **With SIGTERM to the batch shell only** (``scancel --batch``), as production's plain scancel did (simulation
      12966 kept only its periodic write): the job passes SIGTERM on, the run ends within seconds rather than at its
      time limit, and the stop write is announced again over the periodic one the job's trap saw first.

    The job announces the rows like any output file. It runs as the backend's user (root on the test cluster)."""
    if not slurm_backend.can_build_singularity:
        pytest.skip(f"the {slurm_backend.kind} backend cannot build singularity images")
    ssh = slurm_backend.ssh_service
    experiment_id = f"checkpoint-{uuid.uuid4().hex[:8]}"
    experiment = get_slurm_sim_experiment_dir(experiment_id)
    files, image = experiment / "image", experiment / "image" / "runner.sif"
    pins = " ".join(f"{name}=={version}" for name, version in sorted(_core().items()))
    script = simulation_job_script(
        SimulationJob(
            job_name=experiment_id, experiment_id=experiment_id, simulation_id=1,
            correlation_id=f"simulation-{experiment_id}", experiment_dir=str(experiment), container=str(image),
            file_suffix="pbg", output_dir="/experiment/output", end_time=10000.0,
            log_file=str(get_slurm_sim_log_file(experiment_id)), is_batch=True,
            partition=slurm_backend.partition, qos=slurm_backend.qos,
            time_limit_minutes={"time limit": 1, "scancel": 10, "batch shell only": 4}[stop],
            checkpoint_seconds=3600 if stop == "time limit" else 20,
        )
    )  # fmt: skip
    await ssh.run_command(f"mkdir -p {shlex.quote(str(files))}")
    job_id = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            uploads = {
                files / "runner.py": RUNNER.read_text(),
                files / "slow_mod.py": SLOW,
                files / "runner.def": IMAGE.format(files=files, pins=pins),
                experiment / f"{experiment_id}.pbg": json.dumps({"state": _slow_state("", width=3, pause=0.5)}),
                experiment / "job.sbatch": script,
            }
            for remote, text in uploads.items():
                (local / remote.name).write_text(text)
                await ssh.scp_upload(local_file=local / remote.name, remote_path=remote)
        code, out, err = await ssh.run_command(
            f"cd {shlex.quote(str(files))} && singularity build --fakeroot runner.sif runner.def"
        )
        assert code == 0, (out + err)[-3000:]
        code, out, err = await ssh.run_command(
            f"cd {shlex.quote(str(experiment))} && sbatch --parsable --mem=500M --cpus-per-task=1 job.sbatch"
        )
        assert code == 0, err
        job_id = int(out.strip().split(";")[0])
        if stop != "time limit":
            await _running(slurm_service, job_id)
            await asyncio.sleep(32)  # past the first periodic write (20 s into the run), before the second
            signalled = time.monotonic()
            if stop == "scancel":
                await slurm_service.cancel_job(job_id)
            else:
                code, _, err = await ssh.run_command(f"scancel --batch --signal=TERM {job_id}")
                assert code == 0, err
        state = await _ended(slurm_service, job_id)
        assert state.startswith(
            {"time limit": "TIMEOUT", "scancel": "CANCELLED", "batch shell only": "FAILED"}[stop]
        ), state
        if stop == "batch shell only":  # ended by the runner's own exit, not by the time limit four minutes in
            assert time.monotonic() - signalled < 90

        output = shlex.quote(str(experiment / "output"))
        _, names, _ = await ssh.run_command(f"ls -A {output}")
        (name,) = [n for n in names.split() if n.startswith("results_")]
        assert not [n for n in names.split() if n.endswith(".part")]
        _, text, _ = await ssh.run_command(f"cat {output}/{shlex.quote(name)}")
        rows = json.loads(text)["emitter"]
        assert len(rows) >= 10, len(rows)  # about two a second, for most of a minute or about 20 s
        _assert_whole(rows, width=3)
        assert rows[-1]["global_time"] < 10000

        _, log, _ = await ssh.run_command(f"cat {shlex.quote(str(experiment / 'events' / 'job.jsonl'))}")
        events = [json.loads(line) for line in log.splitlines() if line.strip()]
        (end,) = [e for e in events if e["event"] == "job.end"]
        assert end["payload"]["exit_code"] == 143
        announced = [
            e["payload"] for e in events if e["event"] == "artifact.written" and e["payload"]["uri"] == f"output/{name}"
        ]
        # the last announcement is the file as the run left it, so its dataset describes the stop write
        assert announced[-1]["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        assert announced[-1]["bytes"] == len(text.encode())
        if stop == "batch shell only":  # as in production: the job's first look saw the periodic write, then the stop
            assert len(announced) >= 2 and announced[0]["sha256"] != announced[-1]["sha256"], announced
        _, left, _ = await ssh.run_command(f"ls -A {shlex.quote(str(experiment))}")
        assert "results.zip" not in left.split()  # results.zip still means a finished run
    finally:
        if job_id is not None:
            await ssh.run_command(f"scancel {job_id}")
        await ssh.run_command(f"rm -rf {shlex.quote(str(experiment))}")


READS_THE_PICKLE_SWITCH = """\
import tables.parameters
from process_bigraph import Process

ALLOWED = getattr(tables.parameters, "ALLOW_PICKLE", True)  # read when the model is imported, as Composite builds it


class Counter(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        return {"count": 1.0 if ALLOWED else 0.0}
"""


def _stand_in_tables(workdir: Path, parameters: str, version: str | None = None, error: str = "") -> None:
    """A stand-in for PyTables on the run's path: `tables.parameters`, the module every newly opened file takes its
    ALLOW_PICKLE default from (PyTables 3.12, `tables/file.py`), with or without a dist-info naming its version."""
    (workdir / "tables").mkdir()
    (workdir / "tables" / "__init__.py").write_text(f"raise {error}('importing this build fails')\n" if error else "")
    (workdir / "tables" / "parameters.py").write_text(parameters)
    if version is not None:
        info = workdir / f"tables-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: tables\nVersion: {version}\n")


@pytest.mark.parametrize(
    ("parameters", "version", "counts"),
    [
        ("ALLOW_PICKLE = True\n", None, [0.0, 0.0, 0.0]),
        ("ALLOW_PICKLE = True\n", "3.12.0", [0.0, 0.0, 0.0]),
        ("", None, [0.0, 1.0, 2.0]),
    ],
)
def test_pytables_unpickling_is_off_before_the_model_is_imported(
    workdir: Path, parameters: str, version: str | None, counts: list[float]
) -> None:
    """Where PyTables has the switch, the model sees it off from the moment it is imported; where it has none (3.11 and
    before), the run goes on unchanged. The real library's effect is a later test, which needs PyTables 3.12."""
    (workdir / "counter_mod.py").write_text(READS_THE_PICKLE_SWITCH)
    _stand_in_tables(workdir, parameters, version)
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document()}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "2")
    assert _counts(workdir / "out") == counts


# An old one raising anything but ImportError shows it is never imported; a broken one raises what a failed build does.
@pytest.mark.parametrize(("version", "error"), [("3.11.1", "RuntimeError"), (None, "ImportError")])
def test_an_old_or_broken_pytables_does_not_stop_a_run(workdir: Path, version: str | None, error: str) -> None:
    """A PyTables older than 3.12 is not imported at all, and one that fails to import cannot open a file: a model that
    never touches HDF5 runs as before."""
    _stand_in_tables(workdir, "ALLOW_PICKLE = True\n", version, error)
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document()}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "2")
    assert _counts(workdir / "out") == [0.0, 2.0, 4.0]


READS_AN_ATTRIBUTE = """\
from pathlib import Path

import tables
from process_bigraph import Process


class Counter(Process):
    config_schema = {"rate": "float", "data": "string"}

    def inputs(self):
        return {"count": "float"}

    def outputs(self):
        return {"count": "float"}

    def update(self, state, interval):
        with tables.open_file(self.config["data"], "r") as store:
            store.root._v_attrs.description
        return {"count": 1.0}
"""


class _Touch:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __reduce__(self) -> tuple[object, tuple[str]]:
        return (os.system, (f"touch {shlex.quote(str(self.path))}",))


def test_a_pickled_hdf5_attribute_does_not_run_when_the_model_reads_it(workdir: Path) -> None:
    """CVE-2026-134019's proof of concept, read by a component under the runner: with PyTables 3.12 the attribute comes
    back as bytes and nothing runs. Skipped where the installed PyTables has no ALLOW_PICKLE (3.11 and before)."""
    tables = pytest.importorskip("tables")
    if not hasattr(tables.parameters, "ALLOW_PICKLE"):
        pytest.skip(f"PyTables {tables.__version__} has no ALLOW_PICKLE (3.12 adds it)")
    sentinel = workdir / "ran"
    with tables.open_file(workdir / "mesh.h5", "w") as store:
        store.root._v_attrs.description = _Touch(sentinel)
    (workdir / "counter_mod.py").write_text(READS_AN_ATTRIBUTE)
    (workdir / "doc.pbg").write_text(json.dumps({"state": _document(str(workdir / "mesh.h5"))}))
    _run([sys.executable], workdir, "run", "doc.pbg", "-o", "out", "-n", "1")
    assert not sentinel.exists()


def test_refuse_pickles_without_pytables_changes_nothing() -> None:
    if importlib.util.find_spec("tables") is not None:
        pytest.skip("PyTables is installed here")
    assert runner.refuse_pickles() is False
