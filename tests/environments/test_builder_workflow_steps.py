"""The builder workflow's own step scripts (assets/builder/.github/workflows/build.yml), run with bash as GitHub's
runner runs a `shell: bash` step, job after job, each job's artifacts handed on as the workflow hands them on.
Stand-ins take the place of what is outside the runner: GitHub's token endpoint and compose-api (`curl`), the registry
(`skopeo`) and the containers (`docker`: the lock leaves a lock, the read-back runs `builder.read_back_of`'s script for
real, with this interpreter as the image's Python). So the steps' own shell and jq are what is tested: the bundle
written from the files the service serves, the report the service takes (`BuilderReport`), each token's audience as
the verifier checks it, and a build job's step reading nothing its containers left as a link. What GitHub itself does
is not."""

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
import yaml

from compose_api.environments import builder, pixi
from compose_api.environments.builder import BuilderBundle, BuilderReport
from compose_api.environments.builder_tokens import BuilderRepository, Endpoint
from compose_api.environments.source_credentials import PrivateSource
from compose_api.simulation.build_k8s import BUILD_GIT_MOUNT, INSPECTIONS, gitconfig_for
from tests.environments.test_builder_read_back import INSPECTION
from tests.environments.test_builder_workflow import WORKFLOW_FILE

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("git-lfs") is None,
    reason="the steps use jq and git-lfs, which GitHub's runner has",
)

SERVICE = "https://compose.example/"  # as a repository variable may give it, with a trailing slash
REPOSITORY = BuilderRepository("Org/Builder", "1", "2", ".github/workflows/build.yml", frozenset(), SERVICE)
RUN_ID = "4242"
#: what each `${{ }}` a step's `env` holds is, in this run
EXPRESSIONS = {
    "${{ vars.COMPOSE_API_URL }}": SERVICE,
    "${{ inputs.version }}": INSPECTION.label,
    "${{ github.repository }}": REPOSITORY.name,
    "${{ github.run_id }}": RUN_ID,
    "${{ github.token }}": "github-token",
    "${{ github.event.repository.private }}": "false",
}
LOCK = "version: 6\nenvironments: {}\npackages: []\n"
IMAGE = b"an image archive, as docker save writes one"
OIDC_ENDPOINT = "https://token.example/token?api-version=2.0"

CURL = """\
import json, os, shutil, sys, urllib.parse
args = sys.argv[1:]
url = next(a for a in args if a.startswith("https://"))
with open(os.environ["STUB_LOG"], "a") as log:
    if url.startswith(os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]):
        audience = urllib.parse.unquote(url.partition("&audience=")[2])
        log.write(f"token {audience}\\n")
        print(json.dumps({"value": "token-for-" + audience}))
        sys.exit(0)
    assert args[args.index("--proto") + 1] == "=https", args
    log.write(f"call {url} {args[args.index('-H') + 1]}\\n")
    if "-X" in args:
        log.write(f"method {args[args.index('-X') + 1]} {url}\\n")
if "/actions/runs/" in url:  # the run's artifacts by name, as GitHub's API lists them
    print(os.environ["STUB_ARTIFACTS"])
elif url.endswith("/builder/fetch"):
    shutil.copy(os.environ["STUB_BUNDLE"], args[args.index("-o") + 1])
elif url.endswith("/builder/report"):
    shutil.copy(args[args.index("--data-binary") + 1].removeprefix("@"), os.environ["STUB_REPORT"])
"""
SKOPEO = """\
import hashlib, os, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    if args[0] == "login":
        log.write(f"login {args[1]} {args[args.index('--username') + 1]} {sys.stdin.read()}\\n")
        sys.exit(0)
    archive = args[-2].removeprefix("docker-archive:")
    with open(archive, "rb") as image, open(args[args.index("--digestfile") + 1], "w") as digest:
        digest.write("sha256:" + hashlib.sha256(image.read()).hexdigest())
    log.write(f"push {args[-1]}\\n")
"""
DOCKER = """\
import os, subprocess, sys
args = sys.argv[1:]
if args[0] == "save":
    with open(args[args.index("--output") + 1], "wb") as out:
        out.write(os.environ["STUB_IMAGE"].encode())
    sys.exit(0)
if args[0] != "run":
    sys.exit(0)
host, _, inside = args[args.index("--volume") + 1].partition(":")
given = dict(arg.partition("=")[::2] for i, arg in enumerate(args) if i and args[i - 1] == "--env")
volumes = sorted(arg for i, arg in enumerate(args) if i and args[i - 1] == "--volume")
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(f"run {inside} HOME={given.get('HOME')}\\n")
    log.write(f"volumes {inside} {' '.join(volumes)} GIT_CONFIG_GLOBAL={given.get('GIT_CONFIG_GLOBAL')}\\n")
left = os.environ.get("STUB_LEAVES", "files")
if inside == "/workspace":  # pixi lock: a lock, or what the code it ran could leave in its place
    if left == "files":
        with open(os.path.join(host, "pixi.lock"), "w") as lock:
            lock.write(os.environ["STUB_LOCK"])
    elif left == "link":
        os.symlink(os.environ["STUB_SECRET"], os.path.join(host, "pixi.lock"))
    sys.exit(0)
env = {k: v for k, v in os.environ.items() if not k.startswith("STUB_")} | given
code = subprocess.run(["/bin/sh", args[-1]], cwd=host, env=env).returncode
if left == "link":  # what the image's code could leave in place of a reading
    os.replace(os.path.join(host, "installed.txt"), os.path.join(host, "was-installed.txt"))
    os.symlink(os.environ["STUB_SECRET"], os.path.join(host, "installed.txt"))
sys.exit(code)
"""


@pytest.fixture(scope="module")
def workflow() -> dict[Any, Any]:
    read: dict[Any, Any] = yaml.safe_load(WORKFLOW_FILE.read_text())
    return read


@pytest.fixture
def world(tmp_path: Path) -> dict[str, str]:
    """The stand-ins, a file on the runner no step may read, and where the stand-ins write what they were asked."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, source in (("curl", CURL), ("skopeo", SKOPEO), ("docker", DOCKER)):
        (stubs / name).write_text(f"#!{sys.executable}\n{source}")
        (stubs / name).chmod(0o755)
    (tmp_path / "secret").write_text("on the runner alone\n")
    return {
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "GITHUB_ACTOR": "builder-bot",
        "GIT_TERMINAL_PROMPT": "0",  # a refused request fails; the runner has no one to ask
        "STUB_LOG": str(tmp_path / "log"),
        "STUB_BUNDLE": str(tmp_path / "served.json"),
        "STUB_REPORT": str(tmp_path / "reported.json"),
        "STUB_SECRET": str(tmp_path / "secret"),
        "STUB_LOCK": LOCK,
        "STUB_IMAGE": IMAGE.decode(),
        "STUB_ARTIFACTS": json.dumps({"total_count": 1, "artifacts": [{"id": 77, "name": "image"}]}),
        "GITHUB_API_URL": "https://api.github.example",
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
    }


def _bundle(version: str = INSPECTION.label) -> BuilderBundle:
    files = {
        pixi.TOML_FILE: '[workspace]\nname = "w"\n',
        pixi.RUNNER_FILE: "print('runner')\n",
        pixi.OCI_RECIPE: "FROM pixi\n",
        builder.READ_BACK: builder.read_back_of(INSPECTION),
    }
    return BuilderBundle(version=version, pixi_image="ghcr.io/prefix-dev/pixi:0.40.0", files=files)


def _runner(workflow: dict[Any, Any], world: dict[str, str]) -> Callable[..., subprocess.CompletedProcess[str]]:
    def run(job: str, name: str, cwd: Path, **stubs: str) -> subprocess.CompletedProcess[str]:
        """The step, as the runner runs it: its `run` with `bash --noprofile --norc -eo pipefail`, in the job's folder,
        with its own `env` and, only for a job that may ask for one, the variables to ask for an OIDC token with."""
        [step] = [s for s in workflow["jobs"][job]["steps"] if s.get("name") == name]
        env = world | {key: EXPRESSIONS[value] for key, value in step.get("env", {}).items()} | stubs
        if workflow["jobs"][job]["permissions"].get("id-token") == "write":
            env |= {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token", "ACTIONS_ID_TOKEN_REQUEST_URL": OIDC_ENDPOINT}
        script = Path(world["STUB_LOG"]).parent / f"{job}-{re.sub(r'\W+', '-', name)}.sh"
        script.write_text(step["run"])
        cwd.mkdir(parents=True, exist_ok=True)
        command = ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)]
        return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # noqa: S603

    return run


def _log(world: dict[str, str]) -> list[str]:
    log = Path(world["STUB_LOG"])
    return log.read_text().splitlines() if log.exists() else []


def _called(world: dict[str, str], endpoint: Endpoint) -> bool:
    """The service was called at the endpoint with the token minted for that endpoint's audience, as it checks it."""
    audience, log = REPOSITORY.audience_of(endpoint), _log(world)
    return f"token {audience}" in log and f"call {audience} Authorization: Bearer token-for-{audience}" in log


def _hand_to_publish(build: Path, publish: Path) -> None:
    """The build job's artifacts, as the publish job downloads them (the zipped "image" unzipped to its image.tar)."""
    for made in (build / "image.tar", build / "bundle" / pixi.LOCK_FILE, build / "read-back.json"):
        (publish / "built").mkdir(parents=True, exist_ok=True)
        shutil.copy(made, publish / "built")


def _built(run: Callable[..., subprocess.CompletedProcess[str]], world: dict[str, str], tmp_path: Path) -> Path:
    """A run's fetch and build jobs, done: the build job's folder."""
    Path(world["STUB_BUNDLE"]).write_text(_bundle().model_dump_json())
    fetch, build = tmp_path / "fetch", tmp_path / "build"
    assert (done := run("fetch", "Fetch the version's build files from compose-api", fetch)).returncode == 0, done
    shutil.copytree(fetch / "bundle", build / "bundle")
    for step in ("Lock the workspace", "Build the image", "Read the image back", "Save the image"):
        assert (done := run("build", step, build)).returncode == 0, (step, done.stderr)
    return build


def test_a_private_run_reports_its_artifact_measured_and_pushes_nothing(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if a private repository's run pushes to its package (which the cluster cannot pull), reports an
    artifact other than the one its run holds, or a size or sha256 other than its image.tar's."""
    run = _runner(workflow, world)
    publish = tmp_path / "publish"
    build = _built(run, world, tmp_path)
    assert (done := run("publish", "Find the run's image", publish)).returncode == 0, done.stderr
    # the id found is the one downloaded (download-artifact's `artifact-ids`), then reported
    assert Path(world["GITHUB_OUTPUT"]).read_text() == "id=77\n"
    _hand_to_publish(build, publish)
    done = run("publish", "Report the image to compose-api", publish, PRIVATE="true")
    assert done.returncode == 0, done.stderr
    log = _log(world)
    assert not any(line.startswith(("push ", "login ")) for line in log)
    listed = f"https://api.github.example/repos/{REPOSITORY.name}/actions/runs/{RUN_ID}/artifacts?name=image"
    assert f"call {listed} Authorization: Bearer github-token" in log
    assert _called(world, "report")
    report = BuilderReport.model_validate_json(Path(world["STUB_REPORT"]).read_text())
    assert (report.digest, report.image_artifact_id) == (None, 77)
    assert (report.image_sha256, report.image_bytes) == (hashlib.sha256(IMAGE).hexdigest(), len(IMAGE))
    assert report.lock == LOCK and {"installed.txt", "interfaces.json"} <= set(report.read_back)


@pytest.mark.parametrize("artifacts", [[], [{"id": 77, "name": "image"}, {"id": 78, "name": "image"}]])
def test_a_run_without_exactly_one_artifact_image_finds_none(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path, artifacts: list[dict[str, Any]]
) -> None:
    run = _runner(workflow, world)
    publish = tmp_path / "publish"
    _built(run, world, tmp_path)
    listed = json.dumps({"total_count": len(artifacts), "artifacts": artifacts})
    done = run("publish", "Find the run's image", publish, STUB_ARTIFACTS=listed)
    assert done.returncode != 0  # the job stops: nothing is downloaded, pushed or reported
    assert not Path(world["GITHUB_OUTPUT"]).exists() or "id=" not in Path(world["GITHUB_OUTPUT"]).read_text()


def test_a_run_builds_from_the_files_served_and_reports_what_the_service_takes(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    run = _runner(workflow, world)
    Path(world["STUB_BUNDLE"]).write_text(_bundle().model_dump_json())
    fetch, build, publish = (tmp_path / job for job in ("fetch", "build", "publish"))

    done = run("fetch", "Fetch the version's build files from compose-api", fetch)
    assert done.returncode == 0, done.stderr
    assert {p.name: p.read_text() for p in (fetch / "bundle").iterdir()} == _bundle().files | {
        "pixi_image": _bundle().pixi_image
    }
    assert _called(world, "fetch")

    shutil.copytree(fetch / "bundle", build / "bundle")  # the artifact "bundle"
    for step in ("Lock the workspace", "Build the image", "Read the image back", "Save the image"):
        assert (done := run("build", step, build)).returncode == 0, (step, done.stderr)
    assert "run /workspace HOME=/tmp" in _log(world) and "run /read-back HOME=/tmp" in _log(world)

    assert (done := run("publish", "Find the run's image", publish)).returncode == 0, done.stderr
    _hand_to_publish(build, publish)
    assert (done := run("publish", "Report the image to compose-api", publish)).returncode == 0, done.stderr
    assert f"push docker://{builder.package_of(REPOSITORY)}:run-{RUN_ID}" in _log(world)
    assert "login ghcr.io builder-bot github-token" in _log(world)
    assert _called(world, "report")
    report = BuilderReport.model_validate_json(Path(world["STUB_REPORT"]).read_text())
    assert report.digest == "sha256:" + hashlib.sha256(IMAGE).hexdigest()
    assert report.lock == LOCK
    assert set(report.read_back) <= set(INSPECTIONS) and {"installed.txt", "interfaces.json"} <= set(report.read_back)
    assert any(line.startswith("pytest==") for line in report.read_back["installed.txt"].splitlines())
    assert json.loads(report.read_back["interfaces.json"])["argv"][: len(INSPECTION.roots)] == list(INSPECTION.roots)

    assert (done := run("failure", "Tell compose-api the run failed", tmp_path / "failure")).returncode == 0
    assert _called(world, "failure")


def test_a_run_given_another_versions_files_builds_nothing(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    Path(world["STUB_BUNDLE"]).write_text(_bundle(version="other@1").model_dump_json())
    done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", tmp_path / "fetch")
    assert done.returncode != 0
    assert f"compose-api gave the files of other@1, not of {INSPECTION.label}" in done.stderr
    assert not (tmp_path / "fetch" / "bundle").exists()


@pytest.mark.parametrize("missing", [builder.READ_BACK, pixi.OCI_RECIPE])
def test_a_run_missing_a_file_builds_nothing(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path, missing: str
) -> None:
    served = _bundle().model_dump()
    del served["files"][missing]
    Path(world["STUB_BUNDLE"]).write_text(json.dumps(served))
    done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", tmp_path / "fetch")
    assert done.returncode != 0
    assert f"compose-api gave no {missing}" in done.stderr


@pytest.mark.parametrize("leaves", ["link", "nothing"])
def test_the_lock_comes_out_only_as_a_file_pixi_left(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path, leaves: str
) -> None:
    """Locking runs the builder's code, which may leave a link to a file of the runner's in the lock's place."""
    build = tmp_path / "build"
    (build / "bundle").mkdir(parents=True)
    for name, text in _bundle().files.items():
        (build / "bundle" / name).write_text(text)
    (build / "bundle" / "pixi_image").write_text(_bundle().pixi_image)
    done = _runner(workflow, world)("build", "Lock the workspace", build, STUB_LEAVES=leaves)
    assert done.returncode != 0
    assert "pixi left no lock" in done.stderr
    assert not (build / "bundle" / pixi.LOCK_FILE).exists()


def test_a_reading_left_as_a_link_is_left_out(workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path) -> None:
    """Reading back imports the builder's code, which may leave a link to a file of the runner's in a reading's place:
    the report carries the readings that are files, and nothing of the runner's."""
    build = tmp_path / "build"
    (build / "bundle").mkdir(parents=True)
    (build / "bundle" / builder.READ_BACK).write_text(_bundle().files[builder.READ_BACK])
    done = _runner(workflow, world)("build", "Read the image back", build, STUB_LEAVES="link")
    assert done.returncode == 0, done.stderr
    read_back = json.loads((build / "read-back.json").read_text())
    assert "interfaces.json" in read_back and "installed.txt" not in read_back
    assert "on the runner alone" not in (build / "read-back.json").read_text()


PRIVATE_URL = "https://github.com/lab-org/private-model"
SOURCE_TOKEN = "ghs_SENTINELsourcetoken000000000000000000"  # noqa: S105 -- a sentinel, not a credential


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args]
    return subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603


def _private_origin(tmp_path: Path, world: dict[str, str]) -> str:
    """A repository standing in for the private one, reached at its GitHub URL through the runner's own gitconfig:
    its one commit's id."""
    origin = tmp_path / "origin"
    assert _git("init", "-q", str(origin)).returncode == 0
    (origin / "model.py").write_text("PRIVATE = True\n")
    assert _git("-C", str(origin), "add", ".").returncode == 0
    assert _git("-C", str(origin), "commit", "-qm", "model").returncode == 0
    home = Path(world["HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / ".gitconfig").write_text(f'[url "file://{origin}"]\n\tinsteadOf = {PRIVATE_URL}\n')
    return _git("-C", str(origin), "rev-parse", "HEAD").stdout.strip()


def _private_bundle(commit: str, url: str = PRIVATE_URL) -> dict[str, Any]:
    served = _bundle().model_dump()
    served["private"] = {
        "token": SOURCE_TOKEN,
        "sources": [{"url": url, "commit": commit}],
        "gitconfig": "# fetches the sources from their clones\n",
    }
    return served


def test_a_private_version_is_cloned_with_its_token_which_is_revoked_and_left_nowhere(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if the trusted fetch job does not clone each private source at its commit, as a bare clone (a folder
    `.git` would be left out of the artifact), beside the gitconfig it was given; if it does not revoke its token; or
    if the token is left in anything it hands on (the clones' config, the bundle) or in what it prints."""
    commit = _private_origin(tmp_path, world)
    Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle(commit)))
    fetch = tmp_path / "fetch"
    done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", fetch)
    assert done.returncode == 0, done.stderr
    clone = fetch / "bundle" / "git" / "0"
    shown = _git("-C", str(clone), "show", f"{commit}:model.py")
    assert shown.stdout == "PRIVATE = True\n", shown.stderr
    assert _git("-C", str(clone), "rev-parse", "--is-bare-repository").stdout == "true\n"
    assert (fetch / "bundle" / pixi.OCI_GITCONFIG).read_text() == "# fetches the sources from their clones\n"
    assert not (fetch / "bundle.json").exists()
    assert not (fetch / "bundle" / "git" / "lfs").exists() and not (clone / "lfs").exists()  # no LFS rules, no store
    assert "method DELETE https://api.github.com/installation/token" in _log(world)
    assert f"call https://api.github.com/installation/token Authorization: Bearer {SOURCE_TOKEN}" in _log(world)
    basic = base64.b64encode(f"x-access-token:{SOURCE_TOKEN}".encode())
    for path in fetch.rglob("*"):
        if path.is_file():
            assert SOURCE_TOKEN.encode() not in path.read_bytes() and basic not in path.read_bytes(), path
    assert f"::add-mask::{SOURCE_TOKEN}" in done.stdout and f"::add-mask::{basic.decode()}" in done.stdout


def test_a_private_source_that_cannot_be_cloned_builds_nothing_and_its_token_is_still_revoked(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    _private_origin(tmp_path, world)
    Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle("c" * 40)))  # a commit it does not have
    done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", tmp_path / "fetch")
    assert done.returncode != 0
    assert "method DELETE https://api.github.com/installation/token" in _log(world)


def test_a_private_versions_lock_reads_the_clones_and_their_gitconfig_read_only(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if the lock of a version with private sources is not given their clones where its gitconfig fetches
    them from (`gitconfig_for`), and that gitconfig where its recipe's install reads it (`oci_recipe_of`), both
    read-only; or if a version without any is given either."""
    run = _runner(workflow, world)
    for private in (False, True):
        build = tmp_path / f"build-{private}"
        (build / "bundle").mkdir(parents=True)
        for name, text in _bundle().files.items():
            (build / "bundle" / name).write_text(text)
        (build / "bundle" / "pixi_image").write_text(_bundle().pixi_image)
        if private:
            (build / "bundle" / pixi.OCI_SOURCES / "0").mkdir(parents=True)
            (build / "bundle" / pixi.OCI_GITCONFIG).write_text("# the gitconfig\n")
        assert (done := run("build", "Lock the workspace", build)).returncode == 0, done.stderr
    bundle = tmp_path / "build-True" / "bundle"
    assert _log(world)[1] == f"volumes /workspace {tmp_path / 'build-False' / 'lock'}:/workspace GIT_CONFIG_GLOBAL=None"
    mounts = sorted([
        f"{bundle / pixi.OCI_SOURCES}:{BUILD_GIT_MOUNT}:ro",
        f"{bundle / pixi.OCI_GITCONFIG}:{pixi.OCI_GITCONFIG_PATH}:ro",
        f"{tmp_path / 'build-True' / 'lock'}:/workspace",
    ])
    assert f"volumes /workspace {' '.join(mounts)} GIT_CONFIG_GLOBAL={pixi.OCI_GITCONFIG_PATH}" in _log(world)


def test_a_private_clone_still_serves_its_commit_once_through_the_artifact(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if a clone the fetch job makes is no repository once the artifact has carried it to the build job
    (the artifact drops empty folders; git takes a folder without `refs/` for no repository), or if, so carried and
    read-only, the gitconfig the service serves (`gitconfig_for`) does not fetch its commit from it by the source's URL,
    as the lock and the install do."""
    commit = _private_origin(tmp_path, world)
    Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle(commit)))
    fetch = tmp_path / "fetch"
    done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", fetch)
    assert done.returncode == 0, done.stderr
    carried = tmp_path / "carried"
    shutil.copytree(fetch / "bundle" / pixi.OCI_SOURCES, carried)
    for folder in sorted(carried.rglob("*"), key=lambda path: len(path.parts), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()  # what the artifact does
    for path in carried.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)
    gitconfig = tmp_path / "gitconfig"
    served = gitconfig_for([PrivateSource(PRIVATE_URL, commit)], [])
    gitconfig.write_text(served.replace(f"file://{BUILD_GIT_MOUNT}/", f"file://{carried}/"))
    (tmp_path / "home" / ".gitconfig").unlink()  # the origin no longer reachable: only the clone
    target = tmp_path / "lock"
    assert _git("init", "-q", str(target)).returncode == 0
    fetched = subprocess.run(  # noqa: S603
        ["git", "-C", str(target), "fetch", "-q", "--depth", "1", PRIVATE_URL, commit],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "HOME": str(tmp_path / "home"), "GIT_CONFIG_GLOBAL": str(gitconfig)},
    )
    for path in carried.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    assert fetched.returncode == 0, fetched.stderr
    assert _git("-C", str(target), "show", f"{commit}:model.py").stdout == "PRIVATE = True\n"


@contextlib.contextmanager
def _github(
    served: Path, objects: dict[str, bytes], authorization: str, lfs_authorization: str | None = None
) -> Iterator[tuple[str, list[tuple[str, str | None]]]]:
    """A loopback server that stands in for GitHub, where a repository's git and its Git LFS are one host: the
    repositories under ``served`` over git's smart HTTP (git's own `http-backend`) and ``objects`` (id -> bytes) over
    Git LFS, each to a request carrying ``authorization`` (Git LFS's, ``lfs_authorization`` if given) and refused (401)
    to any other: the URL of its repository lab-org/private-model, and the requests it saw (path, Authorization
    header)."""
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def _answer(self, status: int, body: bytes = b"", headers: tuple[tuple[str, str], ...] = ()) -> None:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            given = self.headers.get("Authorization")
            seen.append((self.path, given))
            url = urlsplit(self.path)
            batch, blob = url.path.endswith("/info/lfs/objects/batch"), url.path.startswith("/blob/")
            if given != ((lfs_authorization or authorization) if batch or blob else authorization):
                return self._answer(401)
            if batch:  # the batch API
                port = cast(ThreadingHTTPServer, self.server).server_port
                found = [
                    {
                        "oid": o["oid"],
                        "size": o["size"],
                        "actions": {"download": {"href": f"http://127.0.0.1:{port}/blob/{o['oid']}"}},
                    }
                    for o in json.loads(body)["objects"]
                    if o["oid"] in objects
                ]
                kind = (("Content-Type", "application/vnd.git-lfs+json"),)
                return self._answer(200, json.dumps({"transfer": "basic", "objects": found}).encode(), kind)
            if blob:  # one object's bytes
                oid = url.path.rsplit("/", 1)[-1]
                return self._answer(200, objects[oid]) if oid in objects else self._answer(404)
            cgi = {
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_PROJECT_ROOT": str(served),
                "GIT_HTTP_EXPORT_ALL": "1",
                "REQUEST_METHOD": self.command,
                "PATH_INFO": url.path,
                "QUERY_STRING": url.query,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            }
            command = ["git", "http-backend"]
            done = subprocess.run(command, input=body, env=cgi, capture_output=True, check=False)  # noqa: S603
            head, _, payload = done.stdout.partition(b"\r\n\r\n")
            status, headers = 200, []
            for line in filter(None, head.decode().split("\r\n")):
                name, _, value = line.partition(": ")
                if name == "Status":
                    status = int(value.split()[0])
                else:
                    headers.append((name, value))
            return self._answer(status, payload, tuple(headers))

        do_GET = do_POST = _serve

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/lab-org/private-model", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _lfs_origin(served: Path, content: bytes, lfsconfig: str | None = None) -> tuple[str, str]:
    """A repository at ``served``/lab-org/private-model that `_github` serves, with one more file than
    `_private_origin`'s, weights.bin, under Git LFS (and ``lfsconfig``, if given, as its `.lfsconfig`): the commit's id
    and that file's LFS id."""
    origin = served / "lab-org" / "private-model"
    assert _git("init", "-q", str(origin)).returncode == 0
    assert _git("-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true").returncode == 0
    assert _git("-C", str(origin), "lfs", "install", "--local").returncode == 0
    assert _git("-C", str(origin), "lfs", "track", "*.bin").returncode == 0
    (origin / "model.py").write_text("PRIVATE = True\n")
    (origin / "weights.bin").write_bytes(content)
    if lfsconfig is not None:
        (origin / ".lfsconfig").write_text(lfsconfig)
    assert _git("-C", str(origin), "add", ".").returncode == 0
    assert _git("-C", str(origin), "commit", "-qm", "model and weights").returncode == 0
    return _git("-C", str(origin), "rev-parse", "HEAD").stdout.strip(), hashlib.sha256(content).hexdigest()


def _basic(token: str) -> str:
    return "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def test_a_private_sources_git_lfs_files_reach_the_one_store_the_lock_and_the_build_read(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if, for a private source with a file under Git LFS, the fetch job does not fetch the commit and that
    file from the source's host with the token it was given (git and Git LFS both), into `bundle/git/lfs` (the store the
    served gitconfig's `lfs.storage` names), or leaves a second copy in the clone; or if a checkout of the commit from
    the clone, carried as the artifact carries it, offline, then holds the pointer's few bytes and not the file's (which
    is the case when the store is not the one read)."""
    content = bytes(range(256)) * 2000
    commit, oid = _lfs_origin(tmp_path / "github", content)
    fetch = tmp_path / "fetch"
    with _github(tmp_path / "github", {oid: content}, _basic(SOURCE_TOKEN)) as (url, seen):
        Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle(commit, url)))
        done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", fetch)
    assert done.returncode == 0, done.stderr
    # every request carried the token the job was given, and nothing else
    assert any(path.endswith("/info/lfs/objects/batch") for path, _ in seen), seen
    assert {given for _, given in seen} == {_basic(SOURCE_TOKEN)}, seen
    stored = fetch / "bundle" / pixi.OCI_SOURCES / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
    assert stored.read_bytes() == content
    assert not (fetch / "bundle" / pixi.OCI_SOURCES / "0" / "lfs").exists()
    carried = tmp_path / "carried"
    shutil.copytree(fetch / "bundle" / pixi.OCI_SOURCES, carried)
    served = gitconfig_for([PrivateSource(url, commit)], [])
    assert f"storage = {BUILD_GIT_MOUNT}/lfs" in served  # the store the gitconfig names is the one the job filled

    def checkout(name: str, storage: Path) -> tuple[subprocess.CompletedProcess[str], Path]:
        """The commit, fetched by its URL from the carried clone and checked out offline into a folder ``name`` with
        Git LFS reading ``storage``, as the lock and the build do: the last command's result, and the folder."""
        gitconfig = tmp_path / f"gitconfig-{name}"
        gitconfig.write_text(
            served.replace(f"file://{BUILD_GIT_MOUNT}/", f"file://{carried}/").replace(
                f"storage = {BUILD_GIT_MOUNT}/lfs", f"storage = {storage}"
            )
        )
        target = tmp_path / name
        target.mkdir()
        env = {**os.environ, "HOME": str(tmp_path / "no-home"), "GIT_CONFIG_GLOBAL": str(gitconfig)}
        for step in (
            ["init", "-q"],
            ["lfs", "install", "--local"],
            ["fetch", "-q", "--depth", "1", url, commit],
            ["checkout", "-q", "FETCH_HEAD"],
        ):
            command = ["git", "-C", str(target), *step]
            done = subprocess.run(command, capture_output=True, text=True, check=False, env=env)  # noqa: S603
            if done.returncode != 0:
                break
        return done, target

    done, target = checkout("with-the-store", carried / "lfs")
    assert done.returncode == 0, done.stderr
    assert (target / "weights.bin").read_bytes() == content
    empty = tmp_path / "empty-store"
    empty.mkdir()
    control, control_target = checkout("without-the-file", empty)  # its store lacks the file: it must not give it
    assert control.returncode != 0 or (control_target / "weights.bin").read_bytes() != content


def test_a_private_source_whose_git_lfs_files_cannot_be_fetched_builds_nothing_and_its_token_is_still_revoked(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if the fetch job goes on after Git LFS refused its token (it would hand the build a clone whose large
    files are pointers), or if it then leaves its token unrevoked."""
    content = b"weights" * 1000
    commit, oid = _lfs_origin(tmp_path / "github", content)
    fetch = tmp_path / "fetch"
    with _github(tmp_path / "github", {oid: content}, _basic(SOURCE_TOKEN), _basic("another-token")) as (url, seen):
        Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle(commit, url)))
        done = _runner(workflow, world)("fetch", "Fetch the version's build files from compose-api", fetch)
    assert done.returncode != 0
    assert any(path.endswith("/info/lfs/objects/batch") for path, _ in seen), seen  # git was served; Git LFS refused
    assert not (fetch / "bundle" / pixi.OCI_SOURCES / "lfs").exists()
    assert "method DELETE https://api.github.com/installation/token" in _log(world)


def test_a_private_sources_token_goes_to_the_sources_host_and_to_no_other(
    workflow: dict[Any, Any], world: dict[str, str], tmp_path: Path
) -> None:
    """Falsified if the fetch job sends the token it was given to a host other than the source's own. What a source's
    commit holds is its author's to choose, and Git LFS takes where the commit's large files are from the commit's
    `.lfsconfig` once the clone's HEAD names the commit (made so here, as a runner whose git defaults the branch to
    `source` makes it): a header sent to every host would hand the token to the host that file names, which could read
    every private repository of the organization until the token expires. The other host here is asked, so the file
    is read, and no request to it carries the header; the source's own host, asked for git and Git LFS both, is sent
    it."""
    home = Path(world["HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / ".gitconfig").write_text("[init]\n\tdefaultBranch = source\n")
    with _github(tmp_path / "elsewhere", {}, "the token of no one") as (elsewhere, asked):
        commit, _ = _lfs_origin(tmp_path / "github", b"weights" * 1000, f"[lfs]\n\turl = {elsewhere}/lfs\n")
        with _github(tmp_path / "github", {}, _basic(SOURCE_TOKEN)) as (url, seen):
            Path(world["STUB_BUNDLE"]).write_text(json.dumps(_private_bundle(commit, url)))
            done = _runner(workflow, world)(
                "fetch", "Fetch the version's build files from compose-api", tmp_path / "fetch"
            )
    assert asked, "the commit's .lfsconfig was not read: this proves nothing about where the token goes"
    assert all(given is None for _, given in asked), asked
    assert done.returncode != 0  # its large files are not where the source's host has them: nothing is built
    assert seen and {given for _, given in seen} == {_basic(SOURCE_TOKEN)}, seen
    assert "method DELETE https://api.github.com/installation/token" in _log(world)
