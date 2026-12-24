"""The source scan, run by the read-back scripts as a build runs them and over an entry's pinned source
(``registry/source_check.py``). It is report only; with ``config_scan.ENFORCED`` set (the ``enforced`` fixture) its
findings refuse, until an accepted finding clears them, and fail the manifest check."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from compose_api.environments import builder, compliance, contents, pixi
from compose_api.registry import config_scan, source_check
from compose_api.registry.manifest import AcceptedFinding, RegistryEntry
from compose_api.simulation import build_k8s
from compose_api.simulation.models import EnvironmentVersion, VersionState

SITE = build_k8s.BuildSite(
    namespace="ns", image="apptainer", pvc_claim="c", pvc_mount_path="/pvc", pvc_sub_path="",
    run_as_uid=1, run_as_gid=1, supplemental_groups=(), timeout_seconds=60, ephemeral_storage="",
)  # fmt: skip
DESCRIBE = "import json\nprint(json.dumps({'schema_version': 'pbg-interfaces/1', 'components': []}))\n"
SOURCE = """\
class Bad:
    def update(self, state):
        return eval(self.config["x"])


class Loads:
    def update(self, state):
        import joblib

        return joblib.load(state["path"])


class Good:
    def update(self, state):
        return state
"""


@pytest.fixture
def enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_scan, "ENFORCED", True)


def _package(folder: Path) -> Path:
    package = folder / "scanned_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("raise RuntimeError('the scan must not import what it reads')\n")
    (package / "steps.py").write_text(SOURCE)
    return package


def _inspection(*roots: str) -> build_k8s.Inspection:
    return build_k8s.Inspection(
        python=(sys.executable,), roots=roots, environment="mash-x", label="mash-x@1", describe_script=DESCRIBE
    )


def _read_back(inspection: build_k8s.Inspection, folder: Path, source: Path) -> dict[str, str]:
    """A builder run's read-back, run with `sh` as its build job runs it."""
    folder.mkdir()
    (folder / builder.READ_BACK).write_text(builder.read_back_of(inspection))
    env = {**os.environ, "PYTHONPATH": str(source)}
    result = subprocess.run(  # noqa: S603
        ["/bin/sh", builder.READ_BACK], cwd=folder, env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return {kind: (folder / kind).read_text() for kind in build_k8s.INSPECTIONS if (folder / kind).exists()}


def _version(accepted: list[dict[str, str]]) -> EnvironmentVersion:
    entry = {"id": "scanned", "accepted": accepted}
    return EnvironmentVersion(
        database_id=1, environment_id=1, environment="mash-x", number=1, state=VersionState.READY, simulator_id=1,
        spec={"entries": [entry]}, runtime_contract=pixi.RUNTIME_CONTRACT,
    )  # fmt: skip


def _refused(version: EnvironmentVersion, files: dict[str, str]) -> set[str]:
    findings = contents.readings(version, files).findings
    assert findings is not None
    return set(compliance.refused(findings))


@pytest.mark.usefixtures("enforced")
def test_a_read_back_refuses_what_the_scan_finds_until_it_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(tmp_path / "site")
    monkeypatch.setattr(contents, "version_roots", lambda version: ["scanned_pkg"])
    files = _read_back(_inspection("scanned_pkg"), tmp_path / "read-back", tmp_path / "site")
    bad, loads = "scanned_pkg.steps.Bad", "scanned_pkg.steps.Loads"
    assert _refused(_version([]), files) == {bad, loads}
    accepted = [{"component": bad, "check": "config-driven-exec", "reason": "r", "evidence": "tests/t.py"}]
    assert _refused(_version(accepted), files) == {loads}
    wrong_check = [{**accepted[0], "check": "unsafe-deserialization"}]
    assert _refused(_version(wrong_check), files) == {bad, loads}


@pytest.mark.usefixtures("enforced")
def test_a_root_the_image_has_no_source_for_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contents, "version_roots", lambda version: ["no_such_root"])
    files = _read_back(_inspection("no_such_root"), tmp_path / "read-back", tmp_path)
    assert _refused(_version([]), files) == {"no_such_root"}


@pytest.mark.usefixtures("enforced")
def test_a_scan_that_does_not_run_is_recorded_as_unscanned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contents, "version_roots", lambda version: ["scanned_pkg"])
    monkeypatch.setattr(build_k8s, "_source_scan", lambda: "raise SystemExit(137)\n")
    files = _read_back(_inspection("scanned_pkg"), tmp_path / "read-back", tmp_path)
    assert _refused(_version([]), files) == {"scanned_pkg"}


def _prebuilt(monkeypatch: pytest.MonkeyPatch, inspection: build_k8s.Inspection, scratch: Path) -> dict[str, str]:
    """A prebuilt image's read-back, run with the environment its job gives it."""
    monkeypatch.setattr(build_k8s, "SCRATCH_DIR", str(scratch))
    job: Any = build_k8s.inspection_job("inspect-x", SITE, "image", inspection)
    env = {**os.environ, **{e.name: e.value for e in job.spec.template.spec.containers[0].env}}
    script = build_k8s.prebuilt_inspect_script(inspection)
    result = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    return build_k8s.read_inspection_log(result.stdout)


# a scan that never finishes, with a handler such as the one around each file, and one second to do it in
_STUCK = """\
BUDGET_SECONDS = 1


def _scan_root(root, paths):
    while True:
        try:
            pass
        except Exception:
            pass


"""


@pytest.mark.parametrize("prebuilt", [False, True])
def test_a_scan_out_of_time_records_its_roots_as_unscanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prebuilt: bool
) -> None:
    entry = 'if __name__ == "__main__":'
    stuck = build_k8s._source_scan().replace(entry, _STUCK + entry)
    monkeypatch.setattr(build_k8s, "_source_scan", lambda: stuck)
    inspection = _inspection("scanned_pkg")
    if prebuilt:
        files = _prebuilt(monkeypatch, inspection, tmp_path)
    else:
        files = _read_back(inspection, tmp_path / "read-back", tmp_path)
    interfaces = json.loads(files["interfaces.json"])
    assert interfaces["schema_version"] == "pbg-interfaces/1"  # the other readings are kept
    (record,) = interfaces["source_findings"]
    assert (record["component"], record["check"]) == ("scanned_pkg", "source-unscannable")
    assert "more than 1 s" in record["detail"]


@pytest.mark.parametrize("enforce", [False, True])
def test_the_manifest_check_gives_each_entry_a_time_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], enforce: bool
) -> None:
    def stuck(root: str, paths: object) -> None:
        while True:
            pass

    repository, commit = _repository(tmp_path)
    monkeypatch.setattr(config_scan, "ENFORCED", enforce)
    monkeypatch.setattr(config_scan, "BUDGET_SECONDS", 1)
    monkeypatch.setattr(config_scan, "_scan_root", stuck)
    assert source_check.check([_entry(repository, commit)]) == int(enforce)
    out = capsys.readouterr().out
    assert "scanned_pkg [source-unscannable] the source scan took more than 1 s" in out


def test_records_of_does_not_discard_one_roots_findings_when_another_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two roots in one call: a real one with a genuine finding, and one artificially slow. The slow root is
    recorded as unscanned on its own; the real root's finding, already collected, is not thrown out with it."""
    real_scan_root = config_scan._scan_root
    monkeypatch.setattr(config_scan, "BUDGET_SECONDS", 1)
    (tmp_path / "ok_pkg.py").write_text("def f(x):\n    eval(x)\n")

    def padded(root: str, paths: list[Path]) -> tuple[dict[str, Any], list[config_scan.Finding]]:
        if root == "slow_pkg":
            time.sleep(2)
        return real_scan_root(root, paths)

    monkeypatch.setattr(config_scan, "_scan_root", padded)
    records = config_scan.records_of(
        ["ok_pkg", "slow_pkg"], lambda root: [tmp_path / f"{root}.py"] if root == "ok_pkg" else [tmp_path / "slow"]
    )
    by_component = {r["component"]: r for r in records}
    assert by_component["ok_pkg.f"]["check"] == "config-driven-exec"
    assert by_component["slow_pkg"]["check"] == "source-unscannable"
    assert "more than 1 s" in by_component["slow_pkg"]["detail"]


def test_one_calls_total_budget_stays_bounded_whatever_its_root_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call with many roots does not take root-count times ``BUDGET_SECONDS``: each root's own budget is scaled
    down so the call's total stays within ``TOTAL_BUDGET_SECONDS``."""
    monkeypatch.setattr(config_scan, "BUDGET_SECONDS", 120)
    monkeypatch.setattr(config_scan, "TOTAL_BUDGET_SECONDS", 2)

    def stuck(root: str, paths: list[Path]) -> tuple[dict[str, Any], list[config_scan.Finding]]:
        while True:
            pass

    monkeypatch.setattr(config_scan, "_scan_root", stuck)
    roots = [f"root{i}" for i in range(9)]
    started = time.monotonic()
    records = config_scan.records_of(roots, lambda root: [])
    elapsed = time.monotonic() - started
    assert elapsed < 10  # root-count * BUDGET_SECONDS (9 * 120 s) would be nowhere near done
    assert {r["component"] for r in records} == set(roots)
    assert {r["check"] for r in records} == {"source-unscannable"}


def test_a_root_linked_out_of_the_fetched_tree_is_not_read(tmp_path: Path) -> None:
    _package(tmp_path / "elsewhere")
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "scanned_pkg").symlink_to(tmp_path / "elsewhere" / "scanned_pkg", target_is_directory=True)
    assert source_check.locate(tree, "scanned_pkg") == []


@pytest.mark.parametrize("scan_runs", [True, False])
@pytest.mark.usefixtures("enforced")
def test_a_prebuilt_images_read_back_scans_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scan_runs: bool
) -> None:
    _package(tmp_path / "site")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "site"))
    monkeypatch.setattr(contents, "version_roots", lambda version: ["scanned_pkg"])
    if not scan_runs:
        monkeypatch.setattr(build_k8s, "_source_scan", lambda: "raise SystemExit(137)\n")
    refused = _refused(_version([]), _prebuilt(monkeypatch, _inspection("scanned_pkg"), tmp_path))
    assert refused == ({"scanned_pkg.steps.Bad", "scanned_pkg.steps.Loads"} if scan_runs else {"scanned_pkg"})


@pytest.mark.usefixtures("enforced")
def test_a_scan_that_answers_nothing_is_recorded_as_unscanned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contents, "version_roots", lambda version: ["scanned_pkg"])
    monkeypatch.setattr(build_k8s, "_source_scan", lambda: "\n")
    files = _read_back(_inspection("scanned_pkg"), tmp_path / "read-back", tmp_path)
    assert _refused(_version([]), files) == {"scanned_pkg"}


def test_the_build_jobs_script_stays_within_one_argument() -> None:
    script = build_k8s.inspect_script(_inspection("a" * 40, "b" * 40))
    assert len(script.encode()) < 100_000  # Linux caps one argument at 128 KiB


@pytest.mark.parametrize(
    "record",
    [
        {"component": "elsewhere.Step", "check": "config-driven-exec"},
        {"component": "pkg.Step", "check": "made-up"},
        "not a record",
    ],
)
def test_only_well_formed_records_under_the_roots_are_judged(record: Any) -> None:
    assert compliance.source_findings({"source_findings": [record]}, ["pkg"]) == []
    assert compliance.source_findings({"source_findings": record}, ["pkg"]) == []


def test_unscanned_source_cannot_be_accepted() -> None:
    with pytest.raises(ValidationError):
        AcceptedFinding.model_validate({
            "component": "a.B",
            "check": "source-unscannable",
            "reason": "r",
            "evidence": "t.py",
        })


def _entry(repository: Path, commit: str, **more: Any) -> RegistryEntry:
    return RegistryEntry.model_validate({
        "id": "scanned", "package": "scanned-pkg", "source": "https://example.org", "commit": commit,
        "module_roots": ["scanned_pkg"], "level": "tested",
        "install": {"git": str(repository), "commit": commit}, **more,
    })  # fmt: skip


def _repository(tmp_path: Path) -> tuple[Path, str]:
    repository = tmp_path / "repository"
    _package(repository / "src")
    git = ["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.org"]
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--no-gpg-sign", "-m", "one"]):
        subprocess.run([*git, *command], check=True, capture_output=True)  # noqa: S603
    commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()  # noqa: S603
    return repository, commit


@pytest.mark.usefixtures("enforced")
def test_the_manifest_check_scans_the_pinned_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository, commit = _repository(tmp_path)

    assert source_check.check([_entry(repository, commit)]) == 1
    assert "REFUSED scanned_pkg.steps.Bad [config-driven-exec]" in capsys.readouterr().out
    accepted = [
        {"component": f"scanned_pkg.steps.{name}", "check": check, "reason": "r", "evidence": "tests/t.py"}
        for name, check in (("Bad", "config-driven-exec"), ("Loads", "unsafe-deserialization"))
    ]
    assert source_check.check([_entry(repository, commit, accepted_findings=accepted)]) == 0
    assert source_check.check([_entry(repository, "0" * 40)]) == 1
    assert "could not be fetched" in capsys.readouterr().out


def test_only_added_or_moved_entries_are_checked_on_a_change() -> None:
    before = json.dumps({"entries": [{"id": "a", "commit": "1", "level": "listed"}, {"id": "b", "commit": "1"}]})
    after = json.dumps({
        "entries": [{"id": "a", "commit": "1", "level": "tested"}, {"id": "b", "commit": "2"}, {"id": "c"}]
    })  # fmt: skip
    assert source_check.changed_entries(before, after) == {"b", "c"}


def test_the_scan_is_report_only() -> None:
    assert config_scan.ENFORCED is False


STEP = {"name": "Sums", "kind": "step", "module": "scanned_pkg.other", "outputs": {"total": "float"}}


def test_report_only_records_findings_and_refuses_only_what_was_refused_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(tmp_path / "site")
    monkeypatch.setattr(contents, "version_roots", lambda version: ["scanned_pkg", "no_such_root"])
    files = _read_back(_inspection("scanned_pkg", "no_such_root"), tmp_path / "read-back", tmp_path / "site")
    interfaces = json.loads(files["interfaces.json"])
    interfaces["components"] = [STEP]  # a step the generic port check refuses, with or without the scan
    files["interfaces.json"] = json.dumps(interfaces)
    bad = "scanned_pkg.steps.Bad"
    accepted = [{"component": bad, "check": "config-driven-exec", "reason": "seen", "evidence": "tests/t.py"}]
    findings = contents.readings(_version(accepted), files).findings
    assert findings is not None
    assert set(compliance.refused(findings)) == {"scanned_pkg.other.Sums"}
    scanned = {f["component"]: f for f in findings if f["component"] != "scanned_pkg.other.Sums"}
    assert set(scanned) == {bad, "scanned_pkg.steps.Loads", "no_such_root"}
    assert {f["severity"] for f in scanned.values()} == {"warn"}
    assert scanned[bad]["accepted"] == "seen"


@pytest.mark.parametrize("prebuilt", [False, True])
@pytest.mark.parametrize("enforce", [False, True])
def test_a_scan_that_cannot_run_at_all_drops_the_interfaces_only_when_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prebuilt: bool, enforce: bool
) -> None:
    """Report only, the checks that judge the interfaces still have them."""
    monkeypatch.setattr(config_scan, "ENFORCED", enforce)
    monkeypatch.setattr(build_k8s, "_source_scan", lambda: "raise SystemExit(137)\n")
    monkeypatch.setattr(build_k8s, "_SCAN_FAILED", "raise SystemExit(137)\n")
    described = {"schema_version": "pbg-interfaces/1", "components": []}
    if not prebuilt:
        files = _read_back(_inspection("scanned_pkg"), tmp_path / "read-back", tmp_path)
    else:
        files = _prebuilt(monkeypatch, _inspection("scanned_pkg"), tmp_path)
    assert (json.loads(files["interfaces.json"]) if "interfaces.json" in files else None) == (
        None if enforce else described
    )


def test_report_only_the_manifest_check_prints_and_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repository, commit = _repository(tmp_path)
    assert source_check.check([_entry(repository, commit)]) == 0
    assert "reported scanned_pkg.steps.Bad [config-driven-exec]" in capsys.readouterr().out
    assert source_check.check([_entry(repository, "0" * 40)]) == 0
    assert "could not be fetched" in capsys.readouterr().out


def test_more_findings_than_are_recorded_leave_each_root_marked(tmp_path: Path) -> None:
    (tmp_path / "many.py").write_text("".join(f"def f{i}(x):\n    eval(x)\n" for i in range(250)))
    result = subprocess.run(  # noqa: S603
        [sys.executable, config_scan.__file__, "many"], input="{}", capture_output=True, text=True, check=True,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
    )  # fmt: skip
    records = json.loads(result.stdout)["source_findings"]
    assert len(records) == 201
    assert (records[-1]["component"], records[-1]["check"]) == ("many", "source-unscannable")
