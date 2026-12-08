"""A sandbox version's build (compose_api/environments/sandbox.py, docs/plan-builder-versions.md, "Private entries
(step 3)"), against the real database: its simulator made before its Job, its Job recorded on it once, its token its
own and revoked once the clone has ended; what the Job placed taken as a run's report is (judged, the lock a claim)
and its image then found, never built; a Job that fails, or is gone, fails its version, saying why; and the GitHub
route's watch and routes never touch it. Kubernetes and GitHub are stood in for."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from compose_api.config import get_settings, override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import builder, github_app, lifecycle, sandbox, source_credentials
from compose_api.environments.builder_tokens import RunWord
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from tests.api.test_builder_fetch import _record, _resolving
from tests.environments.test_mash_up_creation import fresh  # noqa: F401
from tests.fixtures.builder_fixtures import REPOSITORY

LOCK = "version: 6\nenvironments: {}\npackages: []\n"
INSTALLED = "pbsim-common==0.1.0\n"


class FakeJobs:
    """The sandbox's Jobs, as `build_k8s.K8sBuilds` answers for them: each state as the test sets it."""

    def __init__(self) -> None:
        self.namespace = "compose-api-sandbox"
        self.states: dict[str, tuple[str, str]] = {}
        self.gone: set[str] = set()

    def state(self, name: str) -> tuple[str, str]:
        if name in self.gone:
            error = RuntimeError("Not Found")
            error.status = 404  # type: ignore[attr-defined]
            raise error
        return self.states.get(name, ("running", ""))

    def logs(self, name: str) -> str:
        return f"== {name} / install ==\nit failed"


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> FakeJobs:
    fake = FakeJobs()
    monkeypatch.setattr(sandbox, "sandbox_builds", lambda: fake)
    return fake


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, str | None]]:
    """The Jobs created (`build_k8s._create`): name, Job, token."""
    made: list[tuple[str, Any, str | None]] = []

    async def create(_jobs: object, name: str, job: Any, token: str | None) -> None:
        made.append((name, job, token))

    monkeypatch.setattr(sandbox, "_create", create)
    return made


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The fresh tokens minted for a Job, and those revoked."""
    seen: dict[str, list[str]] = {"minted": [], "revoked": []}

    async def fresh_token_for(sources: Any) -> str:
        token = f"fresh-{len(seen['minted'])}"
        seen["minted"].append(token)
        return token

    async def revoke(token: str) -> bool:
        seen["revoked"].append(token)
        return True

    monkeypatch.setattr(source_credentials, "fresh_token_for", fresh_token_for)
    monkeypatch.setattr(source_credentials, "revoke", revoke)
    return seen


@pytest.fixture
def pulled(monkeypatch: pytest.MonkeyPatch) -> list[tuple[EnvironmentVersion, SimulatorVersion]]:
    started: list[tuple[EnvironmentVersion, SimulatorVersion]] = []

    async def pull(version: EnvironmentVersion, simulator: SimulatorVersion) -> None:
        started.append((version, simulator))

    monkeypatch.setattr(lifecycle, "pull_builder_version", pull)
    return started


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Path]:
    """A sandbox deployment, its store mounted here: the images folder the Job places into."""
    base = {} if get_settings().simulation_store_base_path else {"simulation_store_base_path": "/store/compose_api"}
    root = tmp_path / "mount"
    with override_settings(
        internal_mount_dir=str(root),
        build_backend="k8s",
        build_k8s_namespace="compose-api-rke",
        build_k8s_pvc_claim="home",
        build_k8s_pvc_mount_path="/store",
        build_k8s_run_as_uid=16997,
        build_k8s_run_as_gid=10000,
        private_builder_route="sandbox",
        sandbox_fence_targets="compose-api:8000",
        **base,
    ):
        images = root / get_settings().namespace / "images"
        images.mkdir(parents=True)
        yield images


async def _sandboxed(database_service: DatabaseServiceSQL, private: bool = True) -> EnvironmentVersion:
    """A new sandbox version: resolving, its `builder` saying where; with a private entry when ``private``."""
    record = {**_record(), "builder": {"place": "sandbox"}}
    if private:
        record["entries"] = [
            {**e, "access_role": "repo-x", "install": {**(e.get("install") or {}), "git": e["install"]["git"]}}
            if (e.get("install") or {}).get("git")
            else e
            for e in record["entries"]
        ]
    return await _resolving(database_service, record)


async def _stored(database_service: DatabaseServiceSQL, version: EnvironmentVersion) -> Any:
    stored = await database_service.get_environments_db().get_version(version.database_id)
    assert stored is not None
    return stored


@pytest.mark.asyncio
async def test_its_job_is_recorded_once_with_a_simulator_of_its_own_and_a_token_of_its_own(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    version = await _sandboxed(database_service)
    started = await sandbox._submit(database_service, version)
    assert started is not None
    name, token = started
    stored = await _stored(database_service, version)
    run = (stored.spec or {})["builder"]
    assert run["place"] == "sandbox" and run["run_id"] == name and name.startswith("sandbox-")
    simulator = await database_service.get_simulator_db().get_simulator(run["simulator_id"])
    assert simulator is not None
    assert simulator.container_def.representation == sandbox.sandbox_definition(version).representation
    assert f"version-{version.database_id}" in simulator.container_def.representation  # the version's own path
    assert [(n, t) for n, _job, t in created] == [(name, token)]
    assert token == tokens["minted"][0]  # minted for this Job, never the cache's
    job = created[0][1]
    copy = job.spec.template.spec.containers[0]
    assert simulator.container_def_hash in copy.command[-1]  # placed where its simulator says, chosen here
    assert await sandbox._submit(database_service, stored) is None  # a version is given one Job
    assert len(created) == 1


@pytest.mark.asyncio
async def test_what_the_job_placed_is_taken_as_a_report_and_its_image_found_never_built(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    pulled: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    monkeypatch.setattr(sandbox, "POLL_SECONDS", 0)
    revoked_when: list[str] = []

    def ended(name: str, container: str) -> bool:
        revoked_when.append(container)
        return True

    monkeypatch.setattr(sandbox, "_container_ended", ended)
    version = await _sandboxed(database_service)
    started = await sandbox._submit(database_service, version)
    assert started is not None
    name, token = started
    stored = await _stored(database_service, version)
    simulator = await database_service.get_simulator_db().get_simulator(stored.spec["builder"]["simulator_id"])
    assert simulator is not None
    (site / f"{simulator.container_def_hash}.pixi.lock").write_text(LOCK)
    (site / f"{simulator.container_def_hash}.installed.txt").write_text(INSTALLED)
    jobs.states[name] = ("completed", "")
    await sandbox.follow(database_service, stored, name, token)
    assert tokens["revoked"] == [token] and revoked_when == ["clone"]  # revoked once its clone ended
    taken = await database_service.get_environments_db().get_by_number(version.environment, version.number)
    assert taken is not None
    assert taken.state == VersionState.BUILDING
    assert (taken.lock, taken.installed, taken.image) == (LOCK, INSTALLED, None)
    assert taken.simulator_id == simulator.database_id
    assert [(v.database_id, s.database_id) for v, s in pulled] == [(version.database_id, simulator.database_id)]
    assert not await database_service.get_environments_db().find_by_lock(
        version.environment, taken.lock_sha256 or "", (taken.spec or {})["runner"]
    )  # a builder's lock is its claim: never handed to anyone else


@pytest.mark.asyncio
async def test_a_job_that_left_no_lock_or_failed_or_is_gone_fails_its_version_saying_why(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    pulled: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    versions = [await _sandboxed(database_service) for _ in range(3)]
    names = []
    for version in versions:
        started = await sandbox._submit(database_service, version)
        assert started is not None
        names.append(started[0])
    jobs.states[names[0]] = ("completed", "")  # but it placed nothing
    jobs.states[names[1]] = ("failed", "BackoffLimitExceeded")
    jobs.gone.add(names[2])
    await sandbox.watch(database_service)
    failures = [(await _stored(database_service, v)).failure or "" for v in versions]
    assert [(await _stored(database_service, v)).state for v in versions] == [VersionState.FAILED] * 3
    assert failures[0] == f"its build in the sandbox ({names[0]}) left no lock"
    assert failures[1] == f"its build failed in the sandbox ({names[1]}): BackoffLimitExceeded"
    assert failures[2] == f"its build failed in the sandbox ({names[2]}): its Job is gone"
    assert pulled == []


@pytest.mark.asyncio
async def test_the_watch_leaves_a_running_job_and_one_this_process_follows(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    running, followed = await _sandboxed(database_service), await _sandboxed(database_service)
    for version in (running, followed):
        await sandbox._submit(database_service, version)
    followed_name = (await _stored(database_service, followed)).spec["builder"]["run_id"]
    jobs.states[followed_name] = ("failed", "BackoffLimitExceeded")
    monkeypatch.setattr(sandbox, "_following", {followed.database_id})
    await sandbox.watch(database_service)
    assert (await _stored(database_service, running)).state == VersionState.RESOLVING
    assert (await _stored(database_service, followed)).state == VersionState.RESOLVING  # its follower's to end


@pytest.mark.asyncio
async def test_the_github_route_never_asks_after_or_takes_a_sandbox_build(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    builder_github: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox version awaits a Job, never a workflow run: the GitHub watch asks GitHub nothing for it, and no run's
    word (whatever id it names) is given it."""

    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    version = await _sandboxed(database_service)
    started = await sandbox._submit(database_service, version)
    assert started is not None
    asked: list[str] = []
    monkeypatch.setattr(github_app.GitHubApp, "installation_token", lambda *a, **k: asked.append("minted"))
    await builder.watch_runs(database_service)
    assert asked == []  # no token minted to ask GitHub about it
    word = RunWord(repository=REPOSITORY, run_id=started[0], run_attempt=builder.FIRST_ATTEMPT, workflow_sha="0" * 40)
    assert await builder.awaiting(database_service, word) is None
    assert (await _stored(database_service, version)).state == VersionState.RESOLVING


def test_a_sandbox_definition_is_the_versions_own() -> None:
    record = {**_record(), "builder": {"place": "sandbox"}}
    one = EnvironmentVersion.model_construct(database_id=1, environment="m", number=1, spec=record)
    two = EnvironmentVersion.model_construct(database_id=2, environment="m", number=2, spec=record)
    assert sandbox.sandbox_definition(one).representation != sandbox.sandbox_definition(two).representation
    assert sandbox.in_sandbox(one) and not sandbox.in_sandbox(
        EnvironmentVersion.model_construct(database_id=3, environment="m", number=3, spec={**record, "builder": {}})
    )


@pytest.mark.asyncio
async def test_files_the_job_left_that_are_not_a_read_back_fail_it_without_repeating_them(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    pulled: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build's files are its claims: a failure says which of them is wrong, never what they hold."""

    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    version = await _sandboxed(database_service)
    started = await sandbox._submit(database_service, version)
    assert started is not None
    stored = await _stored(database_service, version)
    simulator = await database_service.get_simulator_db().get_simulator(stored.spec["builder"]["simulator_id"])
    assert simulator is not None
    (site / f"{simulator.container_def_hash}.pixi.lock").write_text(LOCK)
    (site / f"{simulator.container_def_hash}.interfaces.json").write_text('{"secret-looking": "claim-value"')
    await sandbox.take(database_service, stored, started[0])
    failed = await _stored(database_service, version)
    assert failed.state == VersionState.FAILED
    assert failed.failure.startswith(f"its build in the sandbox ({started[0]}) left ")
    assert "claim-value" not in failed.failure and "secret-looking" not in failed.failure
    assert pulled == []


@pytest.mark.asyncio
async def test_the_watch_never_fails_a_version_between_its_job_being_recorded_and_made(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    tokens: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if `watch`, landing after the Job's name is recorded and before Kubernetes has it, fails the version
    as one whose Job is gone: the Job would then run anyway, for a version no longer counted against the cap."""

    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    async def create(_jobs: object, name: str, job: Any, token: str | None) -> None:
        jobs.gone.add(name)  # not made yet, as Kubernetes would say
        await sandbox.watch(database_service)
        jobs.gone.discard(name)

    async def followed(*_args: Any) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    monkeypatch.setattr(sandbox, "_create", create)
    monkeypatch.setattr(sandbox, "follow", followed)
    version = await _sandboxed(database_service)
    await sandbox.start(database_service, version)
    stored = await _stored(database_service, version)
    assert stored.state == VersionState.RESOLVING and stored.spec["builder"]["run_id"].startswith("sandbox-")
    assert version.database_id not in sandbox._following


async def _placed(database_service: DatabaseServiceSQL, site: Path, version: EnvironmentVersion) -> Any:
    """A started Job's version, and the files it placed in the images folder: its image, the given read-back."""
    started = await sandbox._submit(database_service, version)
    assert started is not None
    stored = await _stored(database_service, version)
    simulator = await database_service.get_simulator_db().get_simulator(stored.spec["builder"]["simulator_id"])
    assert simulator is not None
    (site / f"{simulator.container_def_hash}.sif").write_text("an image\n")
    (site / f"{simulator.container_def_hash}.installed.txt").write_text(INSTALLED)
    return started[0], stored, simulator


@pytest.mark.asyncio
async def test_what_a_failed_build_placed_is_removed_and_what_a_taken_one_placed_is_kept(
    database_service: DatabaseServiceSQL,
    site: Path,
    jobs: FakeJobs,
    created: list[tuple[str, Any, str | None]],
    tokens: dict[str, list[str]],
    pulled: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falsified if failed versions leave their images in the folder every version's image is in (a builder could
    fill it), or if a second take of a Job that was taken (another process's) removes the files the first took."""

    async def no_inspection(_version: EnvironmentVersion) -> None:
        return None

    monkeypatch.setattr(sandbox, "inspection_of", no_inspection)
    name, failing, simulator = await _placed(database_service, site, await _sandboxed(database_service))
    await sandbox.take(database_service, failing, name)  # it left no lock
    assert (await _stored(database_service, failing)).state == VersionState.FAILED
    assert not any(p.name.startswith(simulator.container_def_hash) for p in site.iterdir())

    name, taken, simulator = await _placed(database_service, site, await _sandboxed(database_service))
    (site / f"{simulator.container_def_hash}.pixi.lock").write_text(LOCK)
    await sandbox.take(database_service, taken, name)
    await sandbox.take(database_service, taken, name)  # again, as another process's watch might
    assert (await _stored(database_service, taken)).state == VersionState.BUILDING
    assert (site / f"{simulator.container_def_hash}.sif").exists()
    assert len(pulled) == 1


def _pod(phase: str, **ended: bool) -> Any:
    from kubernetes import client as k8s

    def status(name: str, done: bool) -> Any:
        state = k8s.V1ContainerState(
            terminated=k8s.V1ContainerStateTerminated(exit_code=0) if done else None,
            running=None if done else k8s.V1ContainerStateRunning(),
        )
        return k8s.V1ContainerStatus(name=name, state=state, image="i", image_id="", ready=False, restart_count=0)

    statuses = [status(name, done) for name, done in ended.items()]
    return k8s.V1Pod(status=k8s.V1PodStatus(phase=phase, init_container_statuses=statuses))


@pytest.mark.parametrize(
    ("pods", "ended"),
    [
        ([], False),  # no pod yet (the quota holds it back): its clone has not run
        ([_pod("Pending", fence=True, clone=False)], False),  # cloning: the token is in use
        ([_pod("Pending", fence=False)], False),
        ([_pod("Pending", fence=True, clone=True, install=False)], True),  # the builder's code runs: revoke now
        ([_pod("Failed", fence=True)], True),  # the fence failed it: no clone will run
    ],
    ids=["no pod", "cloning", "fencing", "installing", "fence failed"],
)
def test_the_clone_has_ended_exactly_when_its_container_or_its_pod_has(
    monkeypatch: pytest.MonkeyPatch, pods: list[Any], ended: bool
) -> None:
    """The token's early revocation hangs on this: a clone said ended while it runs would lose its token, and one never
    said ended would leave the token valid while the builder's code runs."""
    asked: list[str] = []

    class Core:
        def list_namespaced_pod(self, namespace: str, label_selector: str) -> Any:
            asked.append(label_selector)
            return type("Pods", (), {"items": pods})()

    fake = FakeJobs()
    fake.core = Core()  # type: ignore[attr-defined]
    monkeypatch.setattr(sandbox, "sandbox_builds", lambda: fake)
    assert sandbox._container_ended("sandbox-abc", "clone") is ended
    assert asked == ["compose-api-build=sandbox-abc"]
