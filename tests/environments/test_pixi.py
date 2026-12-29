"""Composed environments as pixi (docs/plan-environment-composition.md, step 3): the workspace generated from entries,
the definition that installs its lock, and the unprivileged Job that locks it, its script run in bash against a
stand-in for pixi."""

import base64
import datetime
import hashlib
import os
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from compose_api.environments import pixi
from compose_api.environments.pixi import ComposedSpec, PixiLock, composed_definition, pixi_toml
from compose_api.registry.environments import Composition, load_environments
from compose_api.registry.manifest import CurationLevel, Install, Manifest, RegistryEntry, load_manifest
from compose_api.simulation import build_k8s
from compose_api.simulation.build_k8s import (
    BuildSite,
    Evidence,
    EvidenceMissingError,
    LockFailedError,
    lock_job,
    lock_script,
    read_inspection_log,
)

SITE = BuildSite(
    namespace="ns", image="ghcr.io/apptainer/apptainer:1.3.6", pvc_claim="home", pvc_mount_path="/projects/CRBM",
    pvc_sub_path="", run_as_uid=16997, run_as_gid=10000, supplemental_groups=(), timeout_seconds=600,
)  # fmt: skip
WHEN = datetime.datetime(2026, 10, 25, 22, 0, 5, 123, tzinfo=datetime.UTC)
COMPOSITION = Composition(pixi_image="ghcr.io/prefix-dev/pixi@sha256:" + "a" * 64, core={"process-bigraph": "1.9.1"})


def _registry_env() -> ComposedSpec:
    environments = load_environments()
    spec = next(e for e in environments.environments if e.name == "registry_env")
    assert environments.composition is not None
    return ComposedSpec.of(spec, load_manifest(), environments.composition, WHEN)


def test_registry_env_becomes_a_pixi_workspace_pinned_to_releases_and_commits() -> None:
    toml = pixi_toml(_registry_env())
    assert 'exclude-newer = "2026-10-25T22:00:05Z"' in toml  # nothing newer than the resolution date, to the second
    assert 'platforms = ["linux-64"]' in toml
    assert '"python" = "3.12.*"' in toml and '"readdy" = "==2.0.13"' in toml  # conda-forge
    assert '"process-bigraph" = "==1.11.2"' in toml and '"bigraph-schema" = "==1.8.4"' in toml  # the common core
    pbsim = next(e for e in load_manifest().entries if e.id == "pbsim-common").install
    assert pbsim is not None and pbsim.commit is not None
    assert (
        f'"pbsim-common" = {{ "git" = "https://github.com/biosimulations/pbsim_common", "rev" = "{pbsim.commit}" }}'
        in toml
    )
    assert '"pyvcell" = { "version" = "==0.5.2", "extras" = ["native", "ode"] }' in toml
    assert '"tellurium" = "==2.2.13.1"' in toml and '"libvcell" = "==0.0.25"' in toml
    assert toml.index("[dependencies]") < toml.index("[pypi-dependencies]")


def test_development_tooling_comes_from_the_index_whatever_a_git_package_says() -> None:
    # a workspace's `[tool.uv.sources]` sent viva-superpowers to the tip of its branch (0.24.0, bigraph-schema>=1.8.2)
    # while the core pinned 1.8.1, so its first lock failed; pixi 0.68.1 has no switch to ignore sources, so these
    # names are overridden
    parsed = tomllib.loads(pixi_toml(_registry_env()))
    assert parsed["pypi-options"]["dependency-overrides"] == dict.fromkeys(pixi.INDEX_ONLY, ">=0")
    assert not set(pixi.INDEX_ONLY) & set(parsed["pypi-dependencies"])


def test_a_tool_an_entry_installs_itself_is_not_overridden() -> None:
    spec = _registry_env()
    tool = RegistryEntry(
        id="viva-superpowers",
        kind="library",
        package="viva-superpowers",
        source="https://example.org",
        version="0.24.0",
        level=CurationLevel.INSTALLABLE,
        install=Install(pypi="viva-superpowers", version="0.24.0"),
    )
    parsed = tomllib.loads(pixi_toml(ComposedSpec(**{**spec.__dict__, "entries": (*spec.entries, tool)})))
    assert parsed["pypi-dependencies"]["viva-superpowers"] == "==0.24.0"
    assert set(parsed["pypi-options"]["dependency-overrides"]) == set(pixi.INDEX_ONLY) - {"viva-superpowers"}


def test_a_spec_records_its_entries_and_the_runner_types_they_declare() -> None:
    spec = _registry_env()
    recorded = spec.as_json()
    assert recorded["core"] == {"bigraph-schema": "1.8.4", "process-bigraph": "1.11.2"}
    assert recorded["types"] == ["pbsim_common:standard_types"]
    by_id = {e["id"]: e for e in recorded["entries"]}
    assert by_id["readdy"] == {"id": "readdy", "install": None, "conda": {"readdy": "==2.0.13"}}
    assert by_id["pyvcell"]["install"] == {"pypi": "pyvcell", "version": "0.5.2", "extras": ["native", "ode"]}


def test_a_mash_up_names_its_own_entries_and_an_unknown_one_is_refused() -> None:
    environments = load_environments()
    spec = next(e for e in environments.environments if e.name == "registry_env")
    manifest = Manifest(
        entries=[
            RegistryEntry.model_validate({
                "id": "emitters",
                "package": "viva-emitters",
                "source": "https://example.org",
                "version": "0.4.2",
                "module_roots": ["viva_emitters"],
                "level": "tested",
                "install": {"pypi": "viva-emitters", "version": "0.4.2"},
            })
        ]
    )
    mash_up = ComposedSpec.of(spec, manifest, COMPOSITION, WHEN, entries=["emitters"])
    assert '"viva-emitters" = "==0.4.2"' in pixi_toml(mash_up)
    with pytest.raises(KeyError):
        ComposedSpec.of(spec, manifest, COMPOSITION, WHEN, entries=["ghost"])


def test_an_entrys_run_environment_prefixes_reach_the_record_and_the_image_and_no_other_definition_changes() -> None:
    """A component that reads its settings from the environment declares the prefixes a document may set; the image
    carries them for the runner. An environment declaring none records and defines exactly what it did before."""
    environments = load_environments()
    spec = next(e for e in environments.environments if e.name == "registry_env")
    plain = _registry_env()
    assert "run_environment" not in plain.as_json()
    assert (
        "COMPOSE_RUNNER_ENV_PREFIXES"
        not in composed_definition(plain, PixiLock("l\n"), COMPOSITION.pixi_image).representation
    )
    manifest = Manifest(
        entries=[
            RegistryEntry.model_validate({
                "id": "model",
                "package": "model",
                "source": "https://example.org",
                "version": "1.0.0",
                "module_roots": ["model"],
                "level": "tested",
                "install": {"pypi": "model", "version": "1.0.0"},
                "run_environment": ["MODEL_A_", "MODEL_B_"],
            })
        ]
    )
    declaring = ComposedSpec.of(spec, manifest, COMPOSITION, WHEN, entries=["model"])
    assert declaring.as_json()["run_environment"] == ["MODEL_A_", "MODEL_B_"]
    definition = composed_definition(declaring, PixiLock("l\n"), COMPOSITION.pixi_image).representation
    assert 'export COMPOSE_RUNNER_ENV_PREFIXES="MODEL_A_,MODEL_B_"\n' in definition


def test_an_entrys_image_environment_is_exported_by_the_image_and_must_be_plain_words() -> None:
    environments = load_environments()
    spec = next(e for e in environments.environments if e.name == "registry_env")
    base = {"package": "model", "source": "https://example.org", "version": "1.0.0", "module_roots": ["model"],
            "level": "tested", "install": {"pypi": "model", "version": "1.0.0"}}  # fmt: skip
    entry = RegistryEntry.model_validate({"id": "model", **base, "image_environment": {"MODEL_UNTRUSTED": "1"}})
    declaring = ComposedSpec.of(spec, Manifest(entries=[entry]), COMPOSITION, WHEN, entries=["model"])
    assert declaring.as_json()["image_environment"] == {"MODEL_UNTRUSTED": "1"}
    definition = composed_definition(declaring, PixiLock("l\n"), COMPOSITION.pixi_image).representation
    assert 'export MODEL_UNTRUSTED="1"\n' in definition
    assert "image_environment" not in _registry_env().as_json()
    for name, text in (("lower", "1"), ("MODEL_X", "$(id)"), ("MODEL_X", 'a"b'), ("MODEL_X", "a b")):
        with pytest.raises(ValueError, match="image_environment"):
            RegistryEntry.model_validate({"id": "model", **base, "image_environment": {name: text}})


def test_v2ecoli_runs_its_batch_step_only_with_the_untrusted_documents_setting_its_image_exports() -> None:
    entry = next(e for e in load_manifest().entries if e.id == "v2ecoli")
    assert "v2ecoli.steps.batch_baseline_runner" in entry.module_roots
    assert entry.image_environment == {"V2ECOLI_UNTRUSTED_DOCUMENTS": "1"}
    assert "v2ecoli.types:ECOLI_BATCH_TYPES" in entry.types  # the batch step's inplace_dict port
    assert not any(
        "V2ECOLI_UNTRUSTED_DOCUMENTS".startswith(p) for p in entry.run_environment
    )  # a document cannot unset it


def test_v2ecoli_declares_the_dnaa_settings_a_run_may_set_and_not_the_trust_switch() -> None:
    entry = next(e for e in load_manifest().entries if e.id == "v2ecoli")
    assert "DNAA_" in entry.run_environment and "V2ECOLI_DNAA_" in entry.run_environment
    for name in ("V2ECOLI_TRUST_DOCUMENT_FILES", "V2ECOLI_SKIP_CACHE_VERIFY", "PATH", "LD_PRELOAD"):
        assert not name.startswith(tuple(entry.run_environment)), name


def test_the_definition_copies_its_files_in_records_their_hashes_and_installs_the_lock_frozen() -> None:
    """The lock and the runner are files beside the definition, not in it: Apptainer reads a definition one section
    at a time and refuses a section past 64 KiB (registry_env@3's %post, holding a 124 KB lock, failed so). The
    definition records each file's sha256, so its hash, the version's identity, still follows them."""
    spec = _registry_env()
    lock = PixiLock("version: 7\n")
    definition = composed_definition(spec, lock, COMPOSITION.pixi_image).representation
    assert definition.startswith(f"Bootstrap: docker\nFrom: {COMPOSITION.pixi_image}\n")
    assert "pixi install --frozen" in definition and "pixi lock" not in definition  # installs, never re-solves
    assert "version: 7" not in definition and "def run(" not in definition  # the files are not in it
    files = pixi.composed_files(pixi_toml(spec), lock, pixi.runner_source())
    assert files["pixi.lock"] == "version: 7\n" and "def run(path: Path" in files["runner.py"]
    for name, target in (("pixi.toml", "/opt/environment/pixi.toml"), ("pixi.lock", "/opt/environment/pixi.lock")):
        assert f"{pixi.BUILD_FILES}/{name} {target}" in definition
    assert f"{pixi.BUILD_FILES}/runner.py {pixi.RUNNER}" in definition
    lock_hash = hashlib.sha256(files["pixi.lock"].encode()).hexdigest()
    assert f"org.biosimulations.compose.pixi-lock.sha256 {lock_hash}" in definition
    assert 'export COMPOSE_RUNNER_TYPES="pbsim_common:standard_types"' in definition
    assert "apt-get install -y --no-install-recommends git git-lfs ca-certificates" in definition  # git sources need it
    assert "\ngit lfs install --system\n" in definition  # a source's Git LFS files replace their pointers
    assert f"LD_LIBRARY_PATH={pixi.WORKSPACE}/.pixi/envs/default/lib" in definition  # libroadrunner finds libpython
    # the runscript is run by /bin/sh, which has no `source`: it hands pixi's activation to bash
    assert f'exec /bin/bash -c \'source {pixi.SHELL_HOOK} && exec python {pixi.RUNNER} "$@"\' runner "$@"' in definition
    other = composed_definition(spec, PixiLock("version: 7\n# another\n"), COMPOSITION.pixi_image).representation
    assert other != definition  # the lock's hash is in the definition, so its hash is the version's identity
    for section in definition.split("\n%"):
        assert len(section) < 64 * 1024


def test_the_lock_job_runs_pixi_unprivileged_with_nothing_mounted() -> None:
    job: Any = lock_job("lock-abc-x", SITE, COMPOSITION.pixi_image, "[workspace]\n")
    spec = job.spec.template.spec
    (container,) = spec.containers
    assert container.image == COMPOSITION.pixi_image
    assert container.security_context.privileged is False and container.security_context.run_as_user == 16997
    assert container.security_context.allow_privilege_escalation is False
    assert spec.automount_service_account_token is False
    assert [v.name for v in spec.volumes] == ["scratch"] and spec.volumes[0].empty_dir is not None
    env = {e.name: e.value for e in container.env}
    assert base64.b64decode(env[build_k8s.PIXI_TOML_ENV]).decode() == "[workspace]\n"
    assert job.metadata.labels["compose-api-build"] == "lock-abc-x"


@pytest.fixture
def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    """Scratch for the script, and a PATH whose `pixi lock` writes a lock unless the workspace asks for a conflict, and
    whose `pixi exec` records the specs it was given (in `specs`) and runs the command."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "pixi"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = exec ]; then shift\n'
        '  while [ "$1" = --spec ]; do echo "$2" >> specs; shift 2; done\n'
        '  [ "$1" = -- ] && shift; exec "$@"\nfi\n'
        '[ "$1" = lock ] || exit 2\n'
        'if grep -q conflict pixi.toml; then echo "  x No solution: a==1 conflicts with a==2" >&2; exit 1; fi\n'
        'printf "version: 7\\nplatforms: []\\n" > pixi.lock\n'
    )
    fake.chmod(0o755)
    monkeypatch.setattr(build_k8s, "SCRATCH_DIR", str(scratch))
    return scratch, {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def _lock(stand_in: tuple[Path, dict[str, str]], toml: str) -> dict[str, str]:
    _, env = stand_in
    env = {**env, build_k8s.PIXI_TOML_ENV: base64.b64encode(toml.encode()).decode()}
    result = subprocess.run(  # noqa: S603 the Job's script, rendered from test constants
        ["/bin/bash", "-c", lock_script()], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return read_inspection_log(result.stdout)


def test_the_lock_script_prints_the_lock_or_why_it_did_not_resolve(stand_in: tuple[Path, dict[str, str]]) -> None:
    assert _lock(stand_in, "[workspace]\n") == {build_k8s.LOCKED: "version: 7\nplatforms: []\n"}
    refused = _lock(stand_in, "# conflict\n")
    assert list(refused) == [build_k8s.LOCK_ERROR] and "a==1 conflicts with a==2" in refused[build_k8s.LOCK_ERROR]


def test_the_lock_has_git_for_git_sources(stand_in: tuple[Path, dict[str, str]]) -> None:
    """mash-05956395cf@1 failed in production (2026-10-27): "Git executable not found", resolving viva-pde-particle at
    its commit. The Job runs unprivileged in the pixi image, which has no git, so `pixi exec` brings it."""
    scratch, _ = stand_in
    _lock(stand_in, "[workspace]\n")
    assert (scratch / "specs").read_text().split() == [build_k8s.GIT_SPEC]


class FakeBuilds:
    def __init__(self, log: str) -> None:
        self.log = log
        self.created: list[Any] = []

    def create(self, job: Any) -> None:
        self.created.append(job)

    def state(self, name: str) -> tuple[str, str]:
        return "completed", ""

    def container_log(self, name: str, container: str) -> str:
        return self.log


@pytest.mark.asyncio
async def test_locking_returns_the_lock_or_explains_the_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = build_k8s.INSPECT_MARKER
    monkeypatch.setattr(BuildSite, "from_settings", classmethod(lambda cls, s: SITE))
    for log, expected in [
        (f"{marker} pixi.lock\nversion: 7\n\n{marker} end\n", "version: 7\n"),
        (f"{marker} lock.err\nNo solution: a==1 conflicts\n{marker} end\n", LockFailedError("a==1 conflicts")),
        (
            f"{marker} evidence.err\ntests/t.py is not in u at c\n{marker} end\n",
            EvidenceMissingError("is not in u at c"),
        ),
        ("killed\n", RuntimeError("without a lock")),
    ]:
        builds = FakeBuilds(log)
        monkeypatch.setattr(build_k8s, "k8s_builds", lambda b=builds: b)
        if isinstance(expected, Exception):
            with pytest.raises(type(expected), match=str(expected)):
                await build_k8s.lock_composed("[workspace]\n", COMPOSITION.pixi_image, "abcde", poll_seconds=0)
        else:
            assert await build_k8s.lock_composed("[workspace]\n", COMPOSITION.pixi_image, "abcde", poll_seconds=0) == (
                expected
            )
        assert builds.created[0].metadata.name.startswith("lock-")


def _git(*args: str, cwd: Path, env: dict[str, str]) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)  # noqa: S603, S607
    return done.stdout.strip()


def test_the_lock_checks_an_entrys_evidence_at_its_pinned_commit(
    stand_in: tuple[Path, dict[str, str]], tmp_path: Path
) -> None:
    """An entry's evidence is looked up at the commit it is pinned to, before anything is locked: a path its main
    gained later is missing there. The repository here is public (no credential helper at all), so the check is the
    same with or without a token; a repository that cannot be fetched is said so."""
    scratch, env = stand_in
    plain = {**env, "GIT_CONFIG_GLOBAL": str(tmp_path / "none"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "a",
             "GIT_AUTHOR_EMAIL": "a@a", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@a"}  # fmt: skip
    origin = tmp_path / "origin"
    (origin / "tests").mkdir(parents=True)
    (origin / "tests" / "test_gate.py").write_text("def test_gate(): pass\n")
    (origin / "tests" / "link.py").symlink_to("test_gate.py")
    _git("init", "-q", "-b", "main", cwd=origin, env=plain)
    _git("add", ".", cwd=origin, env=plain)
    _git("commit", "-qm", "pinned", cwd=origin, env=plain)
    pinned = _git("rev-parse", "HEAD", cwd=origin, env=plain)
    (origin / "tests" / "test_late.py").write_text("def test_late(): pass\n")
    _git("add", ".", cwd=origin, env=plain)
    _git("commit", "-qm", "later, on main", cwd=origin, env=plain)
    url, absent = "https://github.com/vivarium-collective/gated", "https://github.com/vivarium-collective/absent"
    github = tmp_path / "github.gitconfig"  # GitHub, here: the local repository, and one that is not there
    github.write_text(
        f'[url "file://{origin}"]\n\tinsteadOf = {url}\n[url "file://{tmp_path}/nowhere"]\n\tinsteadOf = {absent}\n'
        "[uploadpack]\n\tallowAnySHA1InWant = true\n"
    )
    env = {**env, "GIT_CONFIG_GLOBAL": str(github), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           build_k8s.PIXI_TOML_ENV: base64.b64encode(b"[workspace]\n").decode()}  # fmt: skip

    def lock(*evidence: Evidence) -> dict[str, str]:
        (scratch / "pixi.lock").unlink(missing_ok=True)
        (scratch / build_k8s.EVIDENCE_ERROR).unlink(missing_ok=True)
        ran = subprocess.run(  # noqa: S603 the Job's script, rendered from test constants
            ["/bin/bash", "-c", lock_script(evidence)], env=env, capture_output=True, text=True, check=False
        )
        assert ran.returncode == 0, ran.stderr
        return read_inspection_log(ran.stdout)

    assert lock(Evidence(url, pinned, ("tests/test_gate.py",))) == {build_k8s.LOCKED: "version: 7\nplatforms: []\n"}
    missing = lock(Evidence(url, pinned, ("tests/test_gate.py", "tests/test_late.py")))
    assert list(missing) == [build_k8s.EVIDENCE_ERROR]
    assert missing[build_k8s.EVIDENCE_ERROR].strip() == f"tests/test_late.py is not a file in {url} at {pinned}"
    # a folder, the repository's root or a link is not a file, though git has an object for each
    for path in ("tests", "tests/link.py"):
        refused = lock(Evidence(url, pinned, (path,)))
        assert refused[build_k8s.EVIDENCE_ERROR].strip() == f"{path} is not a file in {url} at {pinned}"
    assert not (scratch / "pixi.lock").exists()  # nothing was locked
    unfetched = lock(Evidence(absent, pinned, ("tests/test_gate.py",)))
    assert unfetched[build_k8s.EVIDENCE_ERROR].strip() == f"{absent} at {pinned} could not be fetched"


@pytest.mark.parametrize("access_role", [None, "gated-members"])
def test_a_versions_evidence_is_recorded_and_a_missing_one_fails_it(
    access_role: str | None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The spec records each entry's evidence paths; resolving passes them to the lock, at the entry's commit, and a
    missing one fails the version with that reason (not as a conflict). A private entry's evidence goes to the same
    lock as its repository's credentials: one Job reads both, at the one commit.

    A private entry's lock in an undeclared (mash-up) environment is logged; a public entry's lock, or a declared
    environment's, says nothing extra."""
    import asyncio

    caplog.set_level("INFO", logger="compose_api.environments.service")

    from compose_api.environments import service
    from compose_api.environments.source_credentials import PrivateSource
    from compose_api.simulation.models import EnvironmentVersion, VersionState

    gated = RegistryEntry.model_validate({
        "id": "gated", "package": "gated", "source": "https://github.com/o/gated", "commit": "c" * 40,
        "level": "tested", "module_roots": ["gated"],
        "install": {"git": "https://github.com/o/gated", "commit": "c" * 40},
        "accepted_findings": [{"component": "gated.Step", "check": "step-outputs-replace", "reason": "gated",
                               "evidence": "tests/test_gate.py"}],
        **({"access_role": access_role} if access_role else {}),
    })  # fmt: skip
    spec = ComposedSpec(
        environment="mash-gated", entries=(gated,), core=(("process-bigraph", "1.9.1"),), platform="linux-64",
        python_version="3.12", resolved_at=datetime.datetime(2026, 11, 20, tzinfo=datetime.UTC),
    )  # fmt: skip
    recorded = spec.as_json()
    assert recorded["entries"][0]["accepted"] == [gated.accepted_findings[0].model_dump()]

    asked: list[tuple[tuple[PrivateSource, ...], tuple[Evidence, ...]]] = []

    async def lock_composed(
        toml: str,
        image: str,
        suffix: str,
        sources: Sequence[PrivateSource] = (),
        evidence: Sequence[Evidence] = (),
    ) -> str:
        asked.append((tuple(sources), tuple(evidence)))
        raise EvidenceMissingError(f"tests/test_gate.py is not in https://github.com/o/gated at {'c' * 40}")

    failures: list[str] = []

    class Versions:
        async def set_failure(self, version_id: int, failure: str) -> None:
            failures.append(failure)

    class Database:
        def get_environments_db(self) -> Versions:
            return Versions()

    monkeypatch.setattr(build_k8s, "lock_composed", lock_composed)
    version = EnvironmentVersion(
        database_id=1, environment_id=1, environment="mash-gated", number=1, state=VersionState.RESOLVING,
        simulator_id=None,
        spec={**recorded, "pixi_toml": "[workspace]\n", "pixi_image": COMPOSITION.pixi_image},
    )  # fmt: skip
    assert asyncio.run(service.resolve_composed(Database(), version, "abcde")) is None  # type: ignore[arg-type]
    private = (PrivateSource("https://github.com/o/gated", "c" * 40),) if access_role else ()
    assert asked == [(private, (Evidence("https://github.com/o/gated", "c" * 40, ("tests/test_gate.py",)),))]
    (failure,) = failures
    assert failure.startswith("an accepted finding's evidence is missing:\ntests/test_gate.py is not in")
    audited = any("lock reads" in r.message for r in caplog.records)
    assert audited == bool(access_role)  # logged only for the private entry, never for the public one


def test_a_declared_environments_private_lock_is_not_logged_as_a_mash_ups(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The log line is for a mash-up's lock: a declared environment's private lock adds none."""
    import asyncio

    from compose_api.environments import service
    from compose_api.environments.versions import declared
    from compose_api.simulation.models import EnvironmentVersion, VersionState

    caplog.set_level("INFO", logger="compose_api.environments.service")
    declared_name = next(e.name for e in load_environments().environments if e.kind == "shared")
    assert declared(declared_name)  # the name this test relies on being declared

    gated = RegistryEntry.model_validate({
        "id": "gated", "package": "gated", "source": "https://github.com/o/gated", "commit": "c" * 40,
        "level": "tested", "module_roots": ["gated"], "access_role": "gated-members",
        "install": {"git": "https://github.com/o/gated", "commit": "c" * 40},
    })  # fmt: skip
    spec = ComposedSpec(
        environment=declared_name, entries=(gated,), core=(("process-bigraph", "1.9.1"),), platform="linux-64",
        python_version="3.12", resolved_at=datetime.datetime(2026, 11, 20, tzinfo=datetime.UTC),
    )  # fmt: skip
    recorded = spec.as_json()

    async def lock_composed(*args: Any, **kwargs: Any) -> str:
        raise EvidenceMissingError("irrelevant: only whether this was asked, and what was logged, is checked")

    class Versions:
        async def set_failure(self, version_id: int, failure: str) -> None:
            return None

    class Database:
        def get_environments_db(self) -> Versions:
            return Versions()

    monkeypatch.setattr(build_k8s, "lock_composed", lock_composed)
    version = EnvironmentVersion(
        database_id=1, environment_id=1, environment=declared_name, number=1, state=VersionState.RESOLVING,
        simulator_id=None,
        spec={**recorded, "pixi_toml": "[workspace]\n", "pixi_image": COMPOSITION.pixi_image},
    )  # fmt: skip
    assert asyncio.run(service.resolve_composed(Database(), version, "abcde")) is None  # type: ignore[arg-type]
    assert not any("lock reads" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_the_lock_job_is_given_the_evidence_to_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """lock_composed's evidence reaches the Job's script (each path looked up at its commit) before pixi lock."""
    monkeypatch.setattr(BuildSite, "from_settings", classmethod(lambda cls, s: SITE))
    builds = FakeBuilds(f"{build_k8s.INSPECT_MARKER} pixi.lock\nversion: 7\n\n{build_k8s.INSPECT_MARKER} end\n")
    monkeypatch.setattr(build_k8s, "k8s_builds", lambda: builds)
    evidence = Evidence("https://github.com/o/gated", "c" * 40, ("tests/test_gate.py",))
    await build_k8s.lock_composed(
        "[workspace]\n", COMPOSITION.pixi_image, "abcde", poll_seconds=0, evidence=(evidence,)
    )
    (job,) = builds.created
    script = job.spec.template.spec.containers[0].command[-1]
    assert "fetch -q --depth 1 -- https://github.com/o/gated " + "c" * 40 in script
    assert f"ls-tree --format='%(objectmode) %(objecttype)' {'c' * 40} -- tests/test_gate.py" in script
    assert script.index("ls-tree") < script.index("pixi lock")
