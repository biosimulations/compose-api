"""A builder run's read-back (`builder.read_back_of`), run for real: the script the run's build job runs in the image it
built, in the folder it then collects the readings from. Here this interpreter stands in for the image's Python, and a
scratch folder for the job's. It leaves the readings the cluster takes of an image it built, each named as
`build_k8s.INSPECTIONS` names it, and a reading it cannot take is left out, never failing the build."""

import base64
import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path

from compose_api.environments import builder
from compose_api.simulation.build_k8s import DESCRIBE_ENV, INSPECTIONS, Inspection

# a describe script stand-in: prints what it was asked for, as the real one prints a manifest
DESCRIBE = "import json, sys\nprint(json.dumps({'schema_version': 'pbg-interfaces/1', 'argv': sys.argv[1:]}))\n"
INSPECTION = Inspection(
    python=(sys.executable,), roots=("pbsim_common", "biosim_toolkit"), environment="mash-0a364f43c1",
    label="mash-0a364f43c1@2", describe_script=DESCRIBE,
)  # fmt: skip
# a type table the image's runner names, as a composed image's COMPOSE_RUNNER_TYPES does
TYPES = 'standard_types = {"concentration": {"_type": "float", "_units": "mM"}}\n'


def _read_back(inspection: Inspection, folder: Path, **variables: str) -> subprocess.CompletedProcess[str]:
    """The run's read-back as its build job runs it: the script, by its name, with `sh`, in the folder."""
    folder.mkdir()
    (folder / builder.READ_BACK).write_text(builder.read_back_of(inspection))
    env = {k: v for k, v in os.environ.items() if k not in (DESCRIBE_ENV, "COMPOSE_RUNNER_TYPES")} | variables
    return subprocess.run(  # noqa: S603 - the script the service renders, from test constants
        ["/bin/sh", builder.READ_BACK], cwd=folder, env=env, capture_output=True, text=True, check=False
    )


def test_the_run_reads_back_what_the_cluster_reads_of_an_image_it_built(tmp_path: Path) -> None:
    (tmp_path / "image_types.py").write_text(TYPES)
    folder = tmp_path / "read-back"
    result = _read_back(
        INSPECTION, folder, COMPOSE_RUNNER_TYPES="image_types", PYTHONPATH=str(tmp_path)
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    installed = (folder / "installed.txt").read_text().splitlines()
    assert any(line.startswith("pytest==") for line in installed)  # this interpreter's own distributions
    assert installed == sorted(installed, key=str.lower)
    assert json.loads((folder / "types.json").read_text()) == {"concentration": {"_type": "float", "_units": "mM"}}
    described = json.loads((folder / "interfaces.json").read_text())
    assert described["argv"] == [
        "pbsim_common",
        "biosim_toolkit",
        "--env-name",
        "mash-0a364f43c1",
        "--image",
        "mash-0a364f43c1@2",
    ]
    # the readings, by the names a report carries them under, beside the scripts that took them
    assert {p.name for p in folder.iterdir()} - set(INSPECTIONS) == {
        builder.READ_BACK,
        "installed.py",
        "type_tables.py",
        "describe_env.py",
        "source_scan.py",
    }


def test_the_describe_script_run_is_only_the_one_the_run_was_given(tmp_path: Path) -> None:
    """One the job's environment holds is never run: with none given (it could not be fetched at the dispatch), the
    interfaces are not read; with one, the one given is."""
    planted = {DESCRIBE_ENV: base64.b64encode(b"print('planted')\n").decode()}
    none = _read_back(dataclasses.replace(INSPECTION, describe_script=None), tmp_path / "none", **planted)
    assert none.returncode == 0, none.stderr
    assert not (tmp_path / "none" / "interfaces.json").exists()
    given = _read_back(INSPECTION, tmp_path / "given", **planted)
    assert given.returncode == 0, given.stderr
    assert "argv" in json.loads((tmp_path / "given" / "interfaces.json").read_text())


def test_reading_back_never_fails_the_build(tmp_path: Path) -> None:
    failing = Inspection(python=("false",), roots=("x",), environment="e", label="e@1", describe_script="raise 1\n")
    folder = tmp_path / "read-back"
    result = _read_back(failing, folder)
    assert result.returncode == 0, result.stderr
    for reading in ("could not list the installed packages", "could not read the type tables"):
        assert reading in result.stderr
    assert "could not describe the interfaces" in result.stderr
    assert not set(INSPECTIONS) & {p.name for p in folder.iterdir()}
