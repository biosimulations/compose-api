"""The builder workflow's report (docs/plan-builder-versions.md, B4, B5): the trusted publish job of the run a version
awaits reports the image it pushed, by digest, with the lock and read-back its build made. The first report is taken,
once: the version is given that image, in the builder repository's own package, and its claims, judged, and becomes
`building`, and its image is pulled. Anything else gets nothing, and a report that cannot be taken fails its version,
saying why without repeating what was sent. Against the real app and database; only GitHub's key server and the pull
are stood in for."""

import asyncio
import dataclasses
import hashlib
import json
import math
import uuid
from typing import Any

import httpx
import pytest

from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.db.services.environments_db import (
    BuilderBuild,
    EnvironmentsORMExecutor,
    ReportOutcome,
    VersionSource,
)
from compose_api.db.services.simulators_db import SimulatorORMExecutor
from compose_api.environments import builder
from compose_api.simulation import builds
from compose_api.simulation.hpc_utils import get_singularity_hash
from compose_api.simulation.models import EnvironmentVersion, SimulatorVersion, VersionState
from compose_api.simulation.prebuilt import prebuilt_definition
from tests.api.test_authentication import app_with_test_auth0  # noqa: F401
from tests.api.test_builder_fetch import _bearer, _dispatched
from tests.environments.test_mash_up_creation import NEEDED, fresh  # noqa: F401
from tests.fixtures.builder_fixtures import REPOSITORY, ROLE_REPOSITORY, RUN, FakeGitHubActions, role_claims

DIGEST = "sha256:" + "ab" * 32
#: where the builder repository's package is, as GitHub's registry names it: lowercase (REPOSITORY.name is lowercase)
PACKAGE = "ghcr.io/biosimulations/compose-builder"


@pytest.mark.parametrize(
    ("stored", "said"),
    [(True, "is nested deeper than 64 levels"), (False, "is nested too deep to read")],
)
def test_nesting_the_parser_cannot_follow_is_said_as_nesting_whatever_the_python(
    monkeypatch: pytest.MonkeyPatch, stored: bool, said: str
) -> None:
    """Where Python's parser stops is the Python's (3.13 at about 1,000 levels, 3.14 far past 20,000): whichever stops
    it, a read-back the parser gives up on for its depth is said as nesting, as the same file is on a deeper parser."""

    def gives_up(*_args: object, **_kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(json, "loads", gives_up)
    with pytest.raises(builder.ReportError, match=rf"^its interfaces.json {said}$"):
        builder._checked(_nested(65), "interfaces.json", None, stored=stored)


def test_a_kept_read_back_may_nest_64_levels_deep() -> None:
    """Levels of objects and arrays: what the deepest holds is no deeper."""
    builder._checked(_nested(64), "interfaces.json", None, stored=True)
    builder._checked(_nested(64, '1, "k"'), "interfaces.json", None, stored=True)
    with pytest.raises(builder.ReportError, match=r"^its interfaces.json is nested deeper than 64 levels$"):
        builder._checked(_nested(64, "[1]"), "interfaces.json", None, stored=True)
    with pytest.raises(builder.ReportError, match=r"^its interfaces.json is nested deeper than 64 levels$"):
        builder._checked(_nested(65), "interfaces.json", None, stored=True)
    builder._checked(_nested(65), "types.json", None, stored=False)  # never kept: judged only to 64 levels


def test_the_image_is_in_the_builder_repositorys_package_however_its_name_is_written() -> None:
    """GitHub writes a repository's name as its owner cased it (in its tokens' claims too); its registry, only in
    lowercase."""
    cased = dataclasses.replace(REPOSITORY, name="BioSimulations/Compose-Builder")
    assert builder.image_of(cased, DIGEST) == f"{PACKAGE}@{DIGEST}"


LOCK = "version: 6\nenvironments:\n  default: {}\n"
INSTALLED = "process-bigraph==1.11.2\npbsim-common @ git+https://github.com/biosimulations/pbsim-common@0123abc\n"
#: an inspection's interfaces: a step under the version's module roots whose output adds, one outside them, and a
#: module under them that did not import
INTERFACES: dict[str, Any] = {
    "$schema": "https://biosimulations.github.io/process-bigraph-lang/schemas/pbg-interfaces-1.schema.json",
    "schema_version": "1",
    "components": [
        {
            "name": "Accumulates",
            "kind": "step",
            "address": "local:pbsim_common.made.Accumulates",
            "module": "pbsim_common.made",
            "outputs": {"total": "float", "label": "string"},
        },
        {
            "name": "Elsewhere",
            "kind": "step",
            "address": "local:another_package.Elsewhere",
            "module": "another_package",
            "outputs": {"total": "float"},
        },
    ],
    "errors": [{"module": "pbsim_common.broken", "error": "ModuleNotFoundError: No module named 'six'"}],
}
TYPES = {"Count": "float", "Limit": {"_type": "float", "_default": math.inf}}  # never kept: its numbers may be any


def _report(**changes: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "digest": DIGEST,
        "lock": LOCK,
        "read_back": {
            "installed.txt": INSTALLED,
            "interfaces.json": json.dumps(INTERFACES),
            "types.json": json.dumps(TYPES),
        },
    }
    report.update(changes)
    return report


def _token(github_actions: FakeGitHubActions, **claims: Any) -> dict[str, str]:
    return _bearer(github_actions.token(aud=REPOSITORY.audience_of("report"), **claims))


def _overlapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each writer that asks whether its environment holds an image waits after the answer, inside its transaction,
    before it writes: writers sent at once overlap between asking and writing, as they may in production, where
    nothing else lines them up."""
    asks = EnvironmentsORMExecutor._of_simulator

    async def slowly(session: Any, environment_id: int, simulator_id: int) -> Any:
        answer = await asks(session, environment_id, simulator_id)
        await asyncio.sleep(0.3)
        return answer

    monkeypatch.setattr(EnvironmentsORMExecutor, "_of_simulator", staticmethod(slowly))


async def _stored(database_service: DatabaseServiceSQL, version: EnvironmentVersion) -> Any:
    found = await database_service.get_environments_db().get_by_number(version.environment, version.number)
    assert found is not None
    return found


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_the_awaited_runs_report_gives_its_version_its_image_and_claims_and_pulls_it(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    version = await _dispatched(database_service)
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions), json=_report())
    assert answer.status_code == 202, answer.text
    assert answer.json() == {"version": version.label, "state": "building"}

    image = f"{PACKAGE}@{DIGEST}"
    stored = await _stored(database_service, version)
    assert stored.state == VersionState.BUILDING and stored.image == image
    assert stored.lock == LOCK and stored.lock_sha256 == hashlib.sha256(LOCK.encode()).hexdigest()
    assert stored.installed == INSTALLED and stored.interfaces == INTERFACES
    # judged as any read-back is: the step under its roots whose output adds, and the module that did not import
    assert [(f["component"], f["check"], f["severity"]) for f in stored.findings] == [
        ("pbsim_common.made.Accumulates", "step-outputs-replace", "fail"),
        ("pbsim_common.broken", "module-imports", "fail"),
    ]
    assert stored.restricted_to == version.restricted_to  # still its creator's alone
    assert stored.spec["builder"]["run_id"] == RUN  # its run kept

    simulator = await database_service.get_simulator_db().get_simulator(stored.simulator_id)
    assert simulator is not None
    assert simulator.container_def.representation == f"Bootstrap: docker\nFrom: {image}\n"  # pulled, by digest
    assert [(v.database_id, v.state, s.database_id) for v, s in pulls] == [
        (version.database_id, VersionState.BUILDING, simulator.database_id)
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_runs_report_is_taken_once_however_many_are_sent(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token stays valid for minutes, so a report can be sent again, or several at once, each taking overlapping the
    others: one is taken."""
    version = await _dispatched(database_service)
    _overlapping(monkeypatch)
    digests = ["sha256:" + c * 64 for c in "123456"]
    answers = await asyncio.gather(
        *(
            http_api_client.post("/builder/report", headers=_token(github_actions), json=_report(digest=d))
            for d in digests
        )
    )
    taken = [d for d, a in zip(digests, answers, strict=True) if a.status_code == 202]
    assert len(taken) == 1, [a.status_code for a in answers]
    assert sorted(a.status_code for a in answers) == [202] + [404] * (len(digests) - 1)
    stored = await _stored(database_service, version)
    assert stored.image == f"{PACKAGE}@{taken[0]}" and len(pulls) == 1
    again = await http_api_client.post("/builder/report", headers=_token(github_actions), json=_report())
    assert again.status_code == 404 and (await _stored(database_service, version)).image == stored.image


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_reports_of_one_new_image_sent_at_once_make_one_simulator(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding an image's simulator, or making it, is a read and then a write: reports of one new image sent at once,
    each made to wait between the two, make it once (they take the image's container lock, as a fetch of it does)."""
    version = await _dispatched(database_service)
    finds = SimulatorORMExecutor.get_simulator_by_def_hash

    async def slowly(self: SimulatorORMExecutor, singularity_def_hash: str) -> SimulatorVersion | None:
        found = await finds(self, singularity_def_hash)
        await asyncio.sleep(0.3)
        return found

    monkeypatch.setattr(SimulatorORMExecutor, "get_simulator_by_def_hash", slowly)
    digest = "sha256:" + uuid.uuid4().hex * 2  # an image no other test reported
    answers = await asyncio.gather(
        *(
            http_api_client.post("/builder/report", headers=_token(github_actions), json=_report(digest=digest))
            for _ in range(3)
        )
    )
    assert sorted(a.status_code for a in answers) == [202, 404, 404]
    made = get_singularity_hash(prebuilt_definition(f"{PACKAGE}@{digest}"))
    simulators = await database_service.get_simulator_db().list_simulators()
    ones = [s for s in simulators if s.container_def_hash == made]
    assert len(ones) == 1 and (await _stored(database_service, version)).simulator_id == ones[0].database_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize(
    ("claims", "state"),
    [
        ({"run_id": "13809999999"}, None),  # a run this service did not dispatch
        ({"run_attempt": "2"}, None),  # a re-run of the one it did
        ({}, VersionState.FAILED),  # its version failed
        ({}, VersionState.READY),  # its version has had its report
    ],
)
async def test_no_other_run_and_no_finished_version_is_taken(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    claims: dict[str, Any],
    state: VersionState | None,
) -> None:
    version = await _dispatched(database_service)
    if state is not None:
        await database_service.get_environments_db().set_state(version.database_id, state)
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions, **claims), json=_report())
    assert answer.status_code == 404
    assert answer.json()["detail"] == "no builder version awaits this run"
    stored = await _stored(database_service, version)
    assert (stored.state, stored.image, stored.simulator_id, pulls) == (state or VersionState.RESOLVING, None, None, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize("token", ["none", "fetch", "other repository"])
async def test_any_other_caller_is_refused_and_changes_nothing(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    token: str,
) -> None:
    version = await _dispatched(database_service)
    headers = {
        "none": {},
        "fetch": _bearer(github_actions.token()),  # the run's own token, for the other endpoint
        "other repository": _token(github_actions, repository_id="874513"),
    }[token]
    answer = await http_api_client.post("/builder/report", headers=headers, json=_report())
    assert answer.status_code == 401
    assert answer.json() == {"detail": "Invalid authentication credentials"}
    stored = await _stored(database_service, version)
    assert (stored.state, stored.image, pulls) == (VersionState.RESOLVING, None, [])


#: a private repository's run's image, as its publish job reports it: the run's artifact, and what it measured
ARTIFACT: dict[str, Any] = {"image_artifact_id": 16312205011, "image_sha256": "ab" * 32, "image_bytes": 84_721_664}
#: a digest a run sent that is not one: what is wrong with it is said, never what was sent
SENT = "sha256:not-a-digest-but-something-sent"
TAKE = "its run's report cannot be taken: "
UNSTORABLE = "holds text the service cannot store (a NUL character, or half of a surrogate pair)"
UNSTORED_JSON = f"its interfaces.json {UNSTORABLE}"
NUMBER = "its interfaces.json holds a number the service cannot store (NaN, or past a float's range)"
DEEP = "its interfaces.json is nested deeper than 64 levels"


def _nested(depth: int, inner: str = "") -> str:
    """INTERFACES with one more field, arrays nested so that the whole is ``depth`` deep (the object itself is 1), the
    innermost holding ``inner``."""
    return json.dumps(INTERFACES)[:-1] + ', "x": ' + "[" * (depth - 1) + inner + "]" * (depth - 1) + "}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
@pytest.mark.parametrize(
    ("body", "status", "why"),
    [
        (b"{not json", 422, "its report is not a builder report"),
        (_report(digest=SENT), 422, "its report is not a builder report: digest:"),
        (_report(digest="sha256:" + "AB" * 32), 422, "its report is not a builder report: digest:"),
        (
            _report(image="ghcr.io/elsewhere/image@" + DIGEST),
            422,
            "its report is not a builder report: a field it does not have: Extra inputs are not permitted",
        ),
        (
            {**_report(), **{f"x{i}-something-sent": i for i in range(1000)}},  # said once, never named
            422,
            "its report is not a builder report: a field it does not have: Extra inputs are not permitted",
        ),
        (_report(lock=""), 422, "its report is not a builder report: lock:"),
        (_report(digest=None), 422, "its report is not a builder report"),  # no image at all
        ({**_report(), **ARTIFACT}, 422, "its report is not a builder report"),  # a digest and an artifact
        ({**_report(digest=None), **ARTIFACT, "image_bytes": None}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_sha256": None}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_artifact_id": None}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_artifact_id": "16312205011"}, 422, "its report is not a builder"),
        ({**_report(digest=None), **ARTIFACT, "image_bytes": 7.0}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_bytes": True}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_sha256": "AB" * 32}, 422, "its report is not a builder report"),
        ({**_report(digest=None), **ARTIFACT, "image_artifact_id": 0}, 422, "its report is not a builder report"),
        (  # the public repository's run pushes its image: an artifact of it is never taken in its place
            {**_report(digest=None), **ARTIFACT},
            422,
            TAKE + "the public builder repository's run pushes its image: it reports the image's digest",
        ),
        (
            _report(read_back={"run.sh-something-sent" * 1000: "echo"}),
            422,
            "its report is not a builder report: read_back: Value error, it may hold only installed.txt, "
            "interfaces.json, types.json",
        ),
        (_report(read_back={"interfaces.json": "[]"}), 422, TAKE + "its interfaces.json is not a JSON object"),
        (
            _report(read_back={"interfaces.json": json.dumps({"components": "none"})}),
            422,
            TAKE + "its interfaces.json is not in the form an inspection writes",
        ),
        (_report(read_back={"types.json": "{"}), 422, TAKE + "its types.json is not JSON"),
        (  # unclosed and deep: which the parser meets first is the Python's and its thread's stack's; never a 500
            _report(read_back={"types.json": "[" * 100_000}),
            422,
            (TAKE + "its types.json is not JSON", TAKE + "its types.json is nested too deep to read"),
        ),
        # text Postgres cannot store, in text or as JSON decodes it: a version would be left awaiting, its report lost
        (_report(lock=LOCK + "\x00"), 422, f"its report is not a builder report: lock: Value error, it {UNSTORABLE}"),
        (
            _report(read_back={"installed.txt": INSTALLED + "\x00"}),
            422,
            f"its report is not a builder report: read_back: Value error, it {UNSTORABLE}",
        ),
        (_report(lock="\ud800"), 422, "its report is not a builder report"),
        (_report(read_back={"interfaces.json": json.dumps({**INTERFACES, "x": "\x00"})}), 422, TAKE + UNSTORED_JSON),
        (_report(read_back={"interfaces.json": json.dumps({**INTERFACES, "x": "\ud800"})}), 422, TAKE + UNSTORED_JSON),
        (_report(read_back={"interfaces.json": json.dumps({**INTERFACES, "k\x00": 1})}), 422, TAKE + UNSTORED_JSON),
        # never kept, but its text reaches the findings: a port typed T would name it
        (_report(read_back={"types.json": json.dumps({"T": "list[\x00]"})}), 422, f"{TAKE}its types.json {UNSTORABLE}"),
        (_report(read_back={"interfaces.json": json.dumps({**INTERFACES, "x": math.nan})}), 422, TAKE + NUMBER),
        (_report(read_back={"interfaces.json": json.dumps({**INTERFACES, "x": -math.inf})}), 422, TAKE + NUMBER),
        (_report(read_back={"interfaces.json": json.dumps(INTERFACES)[:-1] + ', "x": 1e400}'}), 422, TAKE + NUMBER),
        (_report(read_back={"interfaces.json": _nested(65)}), 422, TAKE + DEEP),
        (_report(read_back={"interfaces.json": _nested(20_000)}), 422, TAKE + DEEP),  # Postgres 15 refuses this deep
        (b" " * (builder.MAX_REPORT_BYTES + 1), 413, f"its report is larger than {builder.MAX_REPORT_BYTES} bytes"),
    ],
)
async def test_a_report_that_cannot_be_taken_fails_its_version_saying_why(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    body: dict[str, Any] | bytes,
    status: int,
    why: str | tuple[str, ...],
) -> None:
    version = await _dispatched(database_service)
    unseen = "sha256:" + uuid.uuid4().hex * 2  # an image no other test reported
    if isinstance(body, dict) and body.get("digest") == DIGEST:
        body = {**body, "digest": unseen}
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    answer = await http_api_client.post(
        "/builder/report", headers={**_token(github_actions), "Content-Type": "application/json"}, content=content
    )
    assert answer.status_code == status, answer.text
    assert answer.json()["detail"].startswith(why), answer.json()["detail"]
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image, pulls) == (
        VersionState.FAILED,
        answer.json()["detail"],
        None,
        [],
    )
    # what is wrong, in a line, never what was sent, however much was
    assert "something-sent" not in stored.failure and len(stored.failure) <= 200
    # and nothing recorded for its image: a report is judged before its image's simulator is made
    definition = prebuilt_definition(f"{PACKAGE}@{unseen}")
    assert await database_service.get_simulator_db().get_simulator_by_def_hash(get_singularity_hash(definition)) is None


#: a table each of whose types names the next twice: judging a port of the first would visit 2**30 types, 60 levels
#: deep (each name is two: the name, then its tuple), within the depth judged
EXPONENTIAL = {f"T{i}": f"tuple[T{i + 1},T{i + 1}]" for i in range(30)} | {"T30": "float"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_read_back_too_large_to_judge_is_taken_and_its_steps_refused(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """Judging a read-back is bounded: past the budget, the steps not judged are refused (as an in-cluster read-back's
    are), and the version is still its creator's to see and fix."""
    version = await _dispatched(database_service)
    doubling = {**INTERFACES, "components": [{**INTERFACES["components"][0], "outputs": {"total": "T0"}}]}
    report = _report(read_back={"interfaces.json": json.dumps(doubling), "types.json": json.dumps(EXPONENTIAL)})
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions), json=report)
    assert answer.status_code == 202, answer.text
    stored = await _stored(database_service, version)
    (refused,) = [f for f in stored.findings if f["check"] == "step-outputs-replace"]
    assert (refused["component"], refused["severity"]) == ("pbsim_common.made.Accumulates", "fail")
    assert refused["detail"] == (
        "a step's results must replace, and its outputs could not be judged: its port types are too large to judge "
        "(over 1000000 steps)"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_report_past_the_cap_is_read_no_further(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """A body sent in pieces, twice the cap long: read only until it is past the cap."""
    version = await _dispatched(database_service)
    piece, sent = 64 * 1024, 0

    async def pieces() -> Any:
        nonlocal sent
        while sent < 2 * builder.MAX_REPORT_BYTES:
            sent += piece
            yield b" " * piece

    answer = await http_api_client.post("/builder/report", headers=_token(github_actions), content=pieces())
    assert answer.status_code == 413
    assert sent <= builder.MAX_REPORT_BYTES + 2 * piece, sent
    assert (await _stored(database_service, version)).state == VersionState.FAILED


@pytest.mark.asyncio
async def test_an_image_reported_while_an_administrator_registers_it_is_held_once(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report and an administrator's registration of the same image in the same environment, at once, overlapping:
    the environment holds it once, and neither fails unanswered (taking the report locks the environment first)."""
    version = await _dispatched(database_service)
    environments_db = database_service.get_environments_db()
    build = await _build(database_service)
    _overlapping(monkeypatch)
    registered = VersionSource(image=build.image, origin="api", created_by="auth0|administrator")
    (outcome, _), (holder, made) = await asyncio.gather(
        environments_db.take_builder_report(version.database_id, RUN, build),
        environments_db.create_version(version.environment, "mash-up", build.simulator_id, registered),
    )
    holders = [v for v in await environments_db.list_versions(version.environment) if v.image == build.image]
    assert len(holders) == 1 and holders[0].database_id == holder.database_id
    assert (outcome, made) in {(ReportOutcome.TAKEN, False), (ReportOutcome.IMAGE_HELD, True)}


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_an_image_another_version_of_its_environment_holds_fails_it_naming_no_version(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """An environment holds an image once: a run reporting one its environment holds fails, and its failure does not
    name the version that holds it, which may be hidden from the version's creator (B4)."""
    version = await _dispatched(database_service)
    image = f"{PACKAGE}@{DIGEST}"
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    holder, _ = await database_service.get_environments_db().create_version(
        version.environment, "mash-up", simulator.database_id, VersionSource(image=image, restricted_to="auth0|other")
    )
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions), json=_report())
    assert answer.status_code == 409
    assert answer.json()["detail"] == "its image is already a version of this environment"
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.simulator_id, pulls) == (
        VersionState.FAILED,
        "its image is already a version of this environment",
        None,
        [],
    )
    assert holder.label not in answer.text and f"@{holder.number}" not in stored.failure


@pytest.mark.asyncio
@pytest.mark.usefixtures("builder_repository")
async def test_a_failed_run_cannot_fail_a_version_whose_report_was_taken(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """Failing a run's version is one step too, taken only while the version awaits that run."""
    version = await _dispatched(database_service)
    environments_db = database_service.get_environments_db()
    assert await environments_db.fail_builder_run(version.database_id, "13809999999", "another run") is False
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions), json=_report())
    assert answer.status_code == 202
    assert await environments_db.fail_builder_run(version.database_id, RUN, "too late") is False
    assert (await _stored(database_service, version)).state == VersionState.BUILDING


async def _build(database_service: DatabaseServiceSQL) -> BuilderBuild:
    """What a report gives its version, as `builder.take_report` makes it, with nothing read back."""
    image = f"{PACKAGE}@{DIGEST}"
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    lock_sha256 = hashlib.sha256(LOCK.encode()).hexdigest()
    return BuilderBuild(simulator.database_id, image, LOCK, lock_sha256, installed=None, interfaces=None, findings=None)


@pytest.mark.asyncio
async def test_a_report_is_taken_only_for_the_run_its_version_awaits_while_it_awaits(
    database_service: DatabaseServiceSQL,
) -> None:
    """Taking a report is one step, which only a version still awaiting that very run takes: the report of another run
    (the version's run replaced after the report was looked up), one taken already, or one for no version changes
    nothing."""
    version = await _dispatched(database_service)
    environments_db = database_service.get_environments_db()
    build = await _build(database_service)
    outcome, stood = await environments_db.take_builder_report(version.database_id, "13809999999", build)
    assert outcome == ReportOutcome.NOT_AWAITED and stood is not None
    assert (stood.state, stood.image, stood.lock_sha256) == (VersionState.RESOLVING, None, None)
    outcome, stood = await environments_db.take_builder_report(version.database_id, RUN, build)
    assert outcome == ReportOutcome.TAKEN and stood is not None
    assert (stood.state, stood.image, stood.lock_sha256) == (VersionState.BUILDING, build.image, build.lock_sha256)
    outcome, stood = await environments_db.take_builder_report(version.database_id, RUN, build)
    assert outcome == ReportOutcome.NOT_AWAITED and stood is not None
    assert (stood.state, stood.image) == (VersionState.BUILDING, build.image)
    assert await environments_db.take_builder_report(10**9, RUN, build) == (ReportOutcome.NOT_AWAITED, None)


@pytest.mark.asyncio
async def test_a_run_failed_while_its_report_is_taken_ends_one_way(
    database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taking a report and failing its run, overlapping: the failure is sent while the taking waits between reading the
    version and writing it. Either the report is taken and the failure refused, or the other way round: never a
    version failed and then given its image over the failure (failing locks only the version's row)."""
    version = await _dispatched(database_service)
    environments_db = database_service.get_environments_db()
    build = await _build(database_service)
    _overlapping(monkeypatch)

    async def fail_meanwhile() -> bool:
        await asyncio.sleep(0.1)  # once the taking has read the version
        return await environments_db.fail_builder_run(version.database_id, RUN, "the run failed")

    (outcome, _), failed = await asyncio.gather(
        environments_db.take_builder_report(version.database_id, RUN, build), fail_meanwhile()
    )
    stored = await _stored(database_service, version)
    assert (outcome, failed, stored.state, stored.failure) in {
        (ReportOutcome.TAKEN, False, VersionState.BUILDING, None),
        (ReportOutcome.NOT_AWAITED, True, VersionState.FAILED, "the run failed"),
    }


@pytest.mark.asyncio
async def test_a_lock_a_builder_claims_hands_no_version_to_anyone(database_service: DatabaseServiceSQL) -> None:
    """A builder version's lock is its run's claim: a version resolving to the same lock is neither refused as a
    repeat of it nor handed it (`find_by_lock`); a version that is not a builder's still is."""
    environments_db = database_service.get_environments_db()
    claimed = await _dispatched(database_service)
    build = await _build(database_service)
    lock_sha256 = build.lock_sha256
    outcome, _ = await environments_db.take_builder_report(claimed.database_id, RUN, build)
    assert outcome == ReportOutcome.TAKEN
    runner = str((claimed.spec or {})["runner"])
    assert await environments_db.find_by_lock(claimed.environment, lock_sha256, runner) is None
    # the same record with no builder run, resolved in this cluster to the same lock: that one is found by it
    record = {k: v for k, v in (claimed.spec or {}).items() if k != "builder"}
    other = await environments_db.create_resolving(claimed.environment, "mash-up", VersionSource(spec=record))
    other_simulator = await builds.simulator_for(
        database_service.get_simulator_db(), prebuilt_definition(f"{PACKAGE}@sha256:{'cd' * 32}")
    )
    assert await environments_db.set_resolved(other.database_id, other_simulator.database_id, LOCK, lock_sha256) is None
    found = await environments_db.find_by_lock(claimed.environment, lock_sha256, runner)
    assert found is not None and found.database_id == other.database_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
@pytest.mark.parametrize("role_run", [False, True])
async def test_a_report_is_taken_only_from_the_repository_its_run_was_dispatched_to(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
    role_run: bool,
) -> None:
    """Falsified if a report is matched to its version by run id alone: the other repository's trusted job, naming the
    run, would set the version's image in its own package."""
    version = await _dispatched(database_service, repository=ROLE_REPOSITORY if role_run else REPOSITORY)
    claims = {} if role_run else role_claims()  # the other repository's token
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions, **claims), json=_report())
    assert answer.status_code == 404
    stored = await _stored(database_service, version)
    assert (stored.state, stored.image, pulls) == (VersionState.RESOLVING, None, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
async def test_a_private_repositorys_report_naming_a_digest_is_refused(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """Falsified if a role's run's digest were taken as a pullable image: a role package cannot be pulled, so the
    version fails saying why, and nothing is pulled."""
    why = "a role's private repository's image cannot be pulled: its run reports its artifact"
    version = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    body = {**_report(digest=None), "digest": DIGEST}
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions, **role_claims()), json=body)
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"] == TAKE + why
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image, pulls) == (VersionState.FAILED, TAKE + why, None, [])


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
async def test_a_private_build_is_taken_as_its_artifact_and_never_pulled(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """Falsified if a private build's artifact were pulled, or its image named anywhere but the builder package by its
    sha256: the image is the docker-archive's hash in the role's package, recorded with the artifact's facts."""
    version = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    body = {**_report(digest=None), **ARTIFACT}
    answer = await http_api_client.post("/builder/report", headers=_token(github_actions, **role_claims()), json=body)
    assert answer.status_code == 202, answer.text
    stored = await _stored(database_service, version)
    assert stored.state == VersionState.BUILDING
    assert stored.image == f"ghcr.io/vivarium-collective/compose-builder-v2ecoli@sha256:{ARTIFACT['image_sha256']}"
    assert stored.spec["builder"]["artifact"] == {
        "run_id": RUN,
        "repository": ROLE_REPOSITORY.name,
        "repository_id": ROLE_REPOSITORY.repository_id,
        "image_artifact_id": ARTIFACT["image_artifact_id"],
        "image_sha256": ARTIFACT["image_sha256"],
        "image_bytes": ARTIFACT["image_bytes"],
    }
    assert [v.database_id for v, _ in pulls] == [version.database_id]  # the build starts; how it runs is ensure_image's


@pytest.mark.asyncio
@pytest.mark.usefixtures("role_builder_repository")
async def test_an_artifact_over_the_cap_fails_the_version_before_anything_is_recorded(
    database_service: DatabaseServiceSQL,
    http_api_client: httpx.AsyncClient,
    github_actions: FakeGitHubActions,
    pulls: list[tuple[EnvironmentVersion, SimulatorVersion]],
) -> None:
    """Falsified if an oversized artifact reached the conversion Job: the version fails with the reason, its image is
    never recorded, and nothing is pulled."""
    version = await _dispatched(database_service, repository=ROLE_REPOSITORY)
    big = {**ARTIFACT, "image_bytes": 1_000}
    body = {**_report(digest=None), **big}
    with override_settings(builder_artifact_max_bytes=999):
        answer = await http_api_client.post(
            "/builder/report", headers=_token(github_actions, **role_claims()), json=body
        )
    assert answer.status_code == 422, answer.text
    why = "the image is 1000 bytes: over the 999-byte cap, so it is not taken"
    assert answer.json()["detail"] == TAKE + why
    stored = await _stored(database_service, version)
    assert (stored.state, stored.failure, stored.image, pulls) == (VersionState.FAILED, TAKE + why, None, [])
