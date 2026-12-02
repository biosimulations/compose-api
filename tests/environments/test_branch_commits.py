"""A commit of any branch, built from source for an administrator (docs/plan-entry-updates.md, "A commit on any
branch"): an entry flagged `updates: branches` moves to any commit its repository holds, and the version that makes is
runnable by its maker and the other environment administrators; `POST /registry/mash-ups/versions` makes the
mash-up of exactly some entries at such commits, restricted so whatever the flag.

GitHub answers as it did when its answers were captured (tests/fixtures/resources/github-commits/); the service's own
rules, the routes and the database are real. The mash-up's lock and build are replaced, as in
tests/environments/test_mash_up_creation.py."""

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException

from compose_api.api.routers import registry as registry_router
from compose_api.api.routers import simulation as simulation_router
from compose_api.authorization import get_caller
from compose_api.config import override_settings
from compose_api.db.database_service import DatabaseServiceSQL
from compose_api.environments import lifecycle, source_credentials
from compose_api.environments import service as environment_service
from compose_api.registry import upstream
from compose_api.registry.manifest import Manifest, RegistryEntry, load_manifest
from compose_api.simulation.models import NewEnvironmentVersion, SimulationFileType, VersionState
from tests.environments.test_mash_up_creation import COPASI, DOSE, NEEDED, USER, fresh  # noqa: F401
from tests.fixtures.mash_up_fixtures import Locks

CAPTURES = Path(__file__).resolve().parents[1] / "fixtures" / "resources" / "github-commits"
REPOSITORY = "/repos/biosimulations/pbsim_common"
ON_A_BRANCH = "04f5dd23a4c7d3f7db01af0ea5c3c5fc8d1ee220"  # dependabot/uv/cryptography-48.0.1: not on main
ON_MAIN = "93ae0b590f00c8cc602f16fb0afaa97e37a09193"  # chore/version-0.1.3.dev0: main contains it
NOBODY_HAS = "e" * 40
_PINNED = next(e for e in load_manifest().entries if e.id == "pbsim-common").install
assert _PINNED is not None and _PINNED.commit is not None
MANIFEST_COMMIT = _PINNED.commit  # the commit the manifest pins pbsim-common at, which its repository holds
PRIVATE_ROLE = "private-role"
ENTRY = "pbsim-common"
OTHERS = sorted(NEEDED - {ENTRY})


@dataclass(frozen=True)
class _Caller:
    subject: str = "auth0|ops"
    roles: frozenset[str] = frozenset({"user", "env-admin"})


ADMIN = _Caller()
ADMIN_WITH_THE_ROLE = _Caller(roles=frozenset({"user", "env-admin", PRIVATE_ROLE}))
NOT_AN_ADMIN = _Caller(subject="auth0|someone", roles=frozenset({"user"}))


def _captured(name: str) -> httpx.Response:
    capture = json.loads((CAPTURES / f"{name}.json").read_text())
    return httpx.Response(capture["status"], json=capture["body"])


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """GitHub's API as captured, for pbsim_common: the requests it was asked."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)  # whatever this machine has, the requests start anonymous
    answers = {
        REPOSITORY: "repository",
        f"{REPOSITORY}/commits/{ON_A_BRANCH}": "commit-on-a-branch",
        f"{REPOSITORY}/commits/{ON_MAIN}": "commit-on-a-branch",  # a commit GitHub has: its answer's shape is the same
        f"{REPOSITORY}/commits/{MANIFEST_COMMIT}": "commit-on-a-branch",
        f"{REPOSITORY}/commits/{NOBODY_HAS}": "commit-not-found",
        f"{REPOSITORY}/compare/main...{ON_A_BRANCH}": "compare-diverged",
        f"{REPOSITORY}/compare/main...{ON_MAIN}": "compare-on-main",
    }
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _captured(answers.get(request.url.path, "repository-not-found"))

    monkeypatch.setattr(upstream, "transport", httpx.MockTransport(answer))
    return seen


def _flagged(monkeypatch: pytest.MonkeyPatch, updates: str | None, **more: Any) -> str:
    """pbsim-common flagged ``updates`` for the test (and anything else ``more`` says): its manifest commit."""
    manifest = load_manifest()
    entries = [e.model_copy(update={"updates": updates, **more}) if e.id == ENTRY else e for e in manifest.entries]
    flagged = Manifest(entries=entries)
    monkeypatch.setattr(environment_service, "load_manifest", lambda: flagged)
    monkeypatch.setattr(lifecycle, "load_manifest", lambda: flagged)
    entry = next(e for e in manifest.entries if e.id == ENTRY)
    assert entry.install is not None and entry.install.commit is not None
    return entry.install.commit


@pytest.fixture
def api(database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    """The registry routes, with the mash-up's lock and build not started."""
    from compose_api import dependencies

    for service in ("get_required_simulation_service", "get_required_job_monitor"):
        monkeypatch.setattr(dependencies, service, lambda: None)

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(lifecycle, "resolve_and_build", nothing)
    app = FastAPI()
    app.include_router(registry_router.config.router, prefix=registry_router.config.prefix)
    with override_settings(environment_admin_role="env-admin"):
        yield app


Post = Callable[..., Any]


@pytest.fixture
def post(api: FastAPI) -> Post:
    async def post(path: str, body: dict[str, Any], caller: _Caller | None = ADMIN) -> httpx.Response:
        async def signed_in() -> _Caller | None:
            return caller

        api.dependency_overrides[get_caller] = signed_in
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as client:
            return await client.post(path, json=body)

    return post


MASH_UPS = "/registry/mash-ups/versions"


def _body(commit: str = ON_A_BRANCH) -> dict[str, Any]:
    return {"entries": {ENTRY: commit}, "with": OTHERS, "note": "a branch of pbsim_common"}


async def _versions(database_service: DatabaseServiceSQL) -> list[Any]:
    return await database_service.get_environments_db().list_versions(lifecycle.mash_up_name(NEEDED))


async def _nothing_was_made(database_service: DatabaseServiceSQL) -> None:
    """No version, and no mash-up's environment row of any set of entries either: GET /registry/environments lists
    a row to anyone, with the entries it names."""
    assert await _versions(database_service) == []
    assert [r for r in await database_service.get_environments_db().environments() if r.kind == "mash-up"] == []


@pytest.mark.asyncio
async def test_an_administrator_makes_a_mash_up_version_at_a_commit_of_a_branch(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_commit = _flagged(monkeypatch, "branches")
    created = await post(MASH_UPS, _body())
    assert created.status_code == 201, created.text
    version = created.json()
    name = lifecycle.mash_up_name(NEEDED)
    assert (version["environment"], version["state"], version["restricted_to"]) == (name, "resolving", ADMIN.subject)
    assert version["spec"]["moved"] == {ENTRY: {"from": manifest_commit, "to": ON_A_BRANCH, "branch": True}}
    # made by the route: the mash-up of exactly these entries, never the default
    environments_db = database_service.get_environments_db()
    record = next(r for r in await environments_db.environments() if r.name == name)
    assert (record.kind, record.entries) == ("mash-up", sorted(NEEDED))
    assert await environments_db.get_default(name) is None
    # asked of GitHub as anyone: the entry is public
    assert [r.url.path for r in github] == [f"{REPOSITORY}/commits/{ON_A_BRANCH}"]
    assert "authorization" not in github[0].headers


@pytest.mark.asyncio
async def test_the_commit_of_a_branch_is_what_the_version_installs(
    post: Post, github: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_commit = _flagged(monkeypatch, "branches")
    created = await post(MASH_UPS, _body())
    assert created.status_code == 201, created.text
    spec = created.json()["spec"]
    [installed] = [e for e in spec["entries"] if e["id"] == ENTRY]
    assert installed["install"]["commit"] == ON_A_BRANCH
    assert ON_A_BRANCH in spec["pixi_toml"] and manifest_commit not in spec["pixi_toml"]


@pytest.mark.asyncio
async def test_only_an_environment_administrator_may_make_one(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, _body(), NOT_AN_ADMIN)
    assert refused.status_code == 403 and "environment administrator" in refused.json()["detail"]
    assert github == []  # GitHub was not asked
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_anonymous_is_asked_to_sign_in(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, _body(), None)
    assert refused.status_code == 401 and "sign in" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_commit_the_repository_does_not_hold_is_a_422(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, _body(NOBODY_HAS))
    assert refused.status_code == 422, refused.text
    assert f"{ENTRY}: biosimulations/pbsim_common has no commit {NOBODY_HAS}" == refused.json()["detail"]
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_the_version_is_seen_by_its_maker_and_administrators_and_by_no_one_else(
    post: Post, api: FastAPI, github: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    made = await post(MASH_UPS, _body())
    assert made.status_code == 201, made.text
    version = f"/registry/environments/{made.json()['environment']}/versions/1"

    async def read(caller: _Caller) -> int:
        async def signed_in() -> _Caller:
            return caller

        api.dependency_overrides[get_caller] = signed_in
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as client:
            return (await client.get(version)).status_code

    assert await read(ADMIN) == 200
    assert await read(_Caller(subject="auth0|another-admin")) == 200
    assert await read(NOT_AN_ADMIN) == 404  # as if there were none


@pytest.mark.asyncio
async def test_github_that_cannot_be_asked_is_a_502_and_nothing_is_made(
    post: Post, database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    monkeypatch.setattr(upstream, "transport", httpx.MockTransport(lambda request: httpx.Response(503)))
    refused = await post(MASH_UPS, _body())
    assert refused.status_code == 502 and "503" in refused.json()["detail"]
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_branchs_name_is_not_a_commit(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, _body("chore/version-0.1.3.dev0"))
    assert refused.status_code == 422 and "is not a full commit" in refused.json()["detail"]
    assert github == []  # the name was refused before GitHub was asked
    await _nothing_was_made(database_service)


NOT_A_COMMIT = {
    "39 hex characters": "a" * 39,
    "41 hex characters": "a" * 41,
    "a short commit": ON_A_BRANCH[:7],
    "empty": "",
    "uppercase": ON_A_BRANCH.upper(),
    "one uppercase character inside": ON_A_BRANCH[:20] + "A" + ON_A_BRANCH[21:],
    "one uppercase character at the end": ON_A_BRANCH[:-1] + "A",
    "a trailing newline": ON_A_BRANCH + "\n",
    "a newline inside": ON_A_BRANCH[:20] + "\n" + ON_A_BRANCH[21:],
    "a slash inside": ON_A_BRANCH[:20] + "/" + ON_A_BRANCH[21:],
    "a slash at the end": ON_A_BRANCH[:-1] + "/",
    "a slash at the start": "/" + ON_A_BRANCH[1:],
    "two dots inside": ON_A_BRANCH[:19] + ".." + ON_A_BRANCH[21:],
    "two dots at the end": ON_A_BRANCH[:-2] + "..",
    "a dot inside": ON_A_BRANCH[:20] + "." + ON_A_BRANCH[21:],
    "a space inside": ON_A_BRANCH[:20] + " " + ON_A_BRANCH[21:],
    "a query inside": ON_A_BRANCH[:20] + "?" + ON_A_BRANCH[21:],
    "a non-hex letter inside": ON_A_BRANCH[:20] + "g" + ON_A_BRANCH[21:],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", ["branches", "main"])
@pytest.mark.parametrize("ref", NOT_A_COMMIT.values(), ids=NOT_A_COMMIT.keys())
async def test_only_forty_lowercase_hex_characters_are_a_commit(
    ref: str, updates: upstream.Updates, github: list[httpx.Request]
) -> None:
    """The commit goes into the path of a request to GitHub, so what is not one is refused before any request names
    it: the `main` flag takes the same word, and answers a name that is not one only for its default branch."""
    with pytest.raises(upstream.CommitRefusedError):
        await upstream.allowed_commit("https://github.com/biosimulations/pbsim_common", ref, updates)
    assert [r.url.path for r in github if "/commits/" in r.url.path or "/compare/" in r.url.path] == []


@pytest.mark.asyncio
async def test_a_commit_with_a_trailing_newline_is_a_422_and_makes_nothing(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, _body(ON_A_BRANCH + "\n"))
    assert refused.status_code == 422 and "is not a full commit" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_refusal_says_what_is_wrong_with_a_commit_that_is_not_lowercase() -> None:
    with pytest.raises(upstream.CommitRefusedError, match="lowercase"):
        await upstream.allowed_commit("https://github.com/biosimulations/pbsim_common", ON_A_BRANCH.upper(), "branches")


@pytest.mark.asyncio
async def test_a_commit_off_the_default_branch_is_taken_only_for_an_entry_flagged_for_branches(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "main")
    refused = await post(MASH_UPS, _body())
    assert refused.status_code == 422 and "not on" in refused.json()["detail"]
    assert "diverged" in refused.json()["detail"]
    await _nothing_was_made(database_service)


async def _administrators_own_route(
    api: FastAPI, database_service: DatabaseServiceSQL, entries: dict[str, str]
) -> httpx.Response:
    """`POST …/environments/{name}/versions` with `entries`, the route a flagged entry's commit moved by already
    (docs/plan-entry-updates.md, step 1), for a mash-up that exists."""
    name = lifecycle.mash_up_name(NEEDED)
    await database_service.get_environments_db().ensure_mash_up(name, sorted(NEEDED))

    async def signed_in() -> _Caller:
        return ADMIN

    api.dependency_overrides[get_caller] = signed_in
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://t") as client:
        return await client.post(f"/registry/environments/{name}/versions", json={"entries": entries})


@pytest.mark.asyncio
async def test_a_commit_of_the_default_branch_makes_a_version_anyone_may_see_on_the_administrators_own_route(
    api: FastAPI, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flag `main` is as it was there: its version is not restricted (docs/plan-entry-updates.md, E2). Only the
    mash-up route restricts whatever the flag (the test after it)."""
    _flagged(monkeypatch, "main")
    created = await _administrators_own_route(api, database_service, {ENTRY: ON_MAIN})
    assert created.status_code == 201, created.text
    assert created.json()["restricted_to"] is None
    assert "branch" not in created.json()["spec"]["moved"][ENTRY]


FLAGGED_AND_MOVED = {
    "a commit of the default branch, for `main`": ("main", ON_MAIN),
    "a commit of a branch, for `branches`": ("branches", ON_A_BRANCH),
    "the manifest's own commit, for `branches`": ("branches", "the manifest's"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "commit"), FLAGGED_AND_MOVED.values(), ids=FLAGGED_AND_MOVED.keys())
async def test_the_mash_up_route_makes_a_version_only_administrators_may_see_whatever_the_flag(
    flag: str,
    commit: str,
    post: Post,
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is built from what the administrator gave, so it is theirs to run until one makes it the default: a
    mash-up has no default when this version is made, and a run is given the first version a mash-up has."""
    manifest_commit = _flagged(monkeypatch, flag)
    made = await post(MASH_UPS, _body(manifest_commit if commit == "the manifest's" else commit))
    assert made.status_code == 201, made.text
    assert made.json()["restricted_to"] == ADMIN.subject
    assert made.json()["state"] == "resolving"
    assert await database_service.get_environments_db().get_default(made.json()["environment"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("flag", "commit"), FLAGGED_AND_MOVED.values(), ids=FLAGGED_AND_MOVED.keys())
async def test_a_mash_up_version_made_here_is_not_used_by_a_run_that_needs_the_same_entries(
    flag: str,
    commit: str,
    post: Post,
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    locks: Locks,
    builds: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest_commit = _flagged(monkeypatch, flag)
    made = await post(MASH_UPS, _body(manifest_commit if commit == "the manifest's" else commit))
    assert made.status_code == 201, made.text
    document = {f"p{i}": {"_type": "process", "address": a} for i, a in enumerate((COPASI, DOSE))}
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": document}))
    tasks = BackgroundTasks()
    inferred = await simulation_router._inferred(path, SimulationFileType.PBG, USER, tasks)
    await tasks()
    name = lifecycle.mash_up_name(NEEDED)
    assert (inferred.mash_up, inferred.version) == (name, 2)  # a version of its own, not the administrator's @1
    environments_db = database_service.get_environments_db()
    default = await environments_db.get_default(name)
    assert default is not None and default.number == 2 and default.restricted_to is None
    mine = await environments_db.get_by_number(name, 1)
    assert mine is not None and mine.restricted_to == ADMIN.subject and mine.state == VersionState.RESOLVING
    assert builds == [f"{name}@2"]


@pytest.mark.asyncio
async def test_a_run_with_the_lock_of_a_restricted_version_is_refused_until_it_is_the_default(
    post: Post,
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    builds: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock is a function of what resolved: the same commits give the same lock, and a lock is one version
    (``resolve_composed``). The other tests' lock Job returns a new lock per request, so they never reach this. When
    the only version of the set is an administrator's restricted one and the run's own resolves to its lock (the
    administrator moved nothing, or the manifest was later pinned to the commit they tried), the run is refused, with
    the version that holds the lock named, rather than handed a version it may not run. An administrator making that
    version the default is what lets runs through."""
    from compose_api.simulation import build_k8s

    async def the_same_packages(*_: object, **__: object) -> str:
        return "version: 7\n# the same packages resolved\n"

    monkeypatch.setattr(build_k8s, "lock_composed", the_same_packages)
    manifest_commit = _flagged(monkeypatch, "branches")
    made = await post(MASH_UPS, _body(manifest_commit))
    assert made.status_code == 201, made.text
    name = lifecycle.mash_up_name(NEEDED)
    environments_db = database_service.get_environments_db()
    theirs = await environments_db.get_by_number(name, 1)
    assert theirs is not None and theirs.restricted_to == ADMIN.subject
    assert await environment_service.resolve_composed(database_service, theirs, "probe") is not None  # its lock is held
    document = {f"p{i}": {"_type": "process", "address": a} for i, a in enumerate((COPASI, DOSE))}
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": document}))

    for refused in (f"it resolves to the same lock as {name}@1", f"{name}@2 is failed: it resolves to the same lock"):
        with pytest.raises(HTTPException) as run:
            await simulation_router._inferred(path, SimulationFileType.PBG, USER, BackgroundTasks())
        assert run.value.status_code == 409 and refused in str(run.value.detail)
    assert builds == []  # no version was built for a run that was refused

    await environments_db.set_default(name, theirs.database_id)  # what `PUT …/default` does with a version
    given, started = await lifecycle.mash_up_for(database_service, NEEDED, "auth0|someone-else")
    assert given.database_id == theirs.database_id
    assert (given.restricted_to, started) == (None, None)  # everyone's now, and not built again


@pytest.mark.asyncio
async def test_a_private_entrys_commit_is_asked_of_github_with_the_services_token(
    post: Post, github: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches", access_role=PRIVATE_ROLE)

    asked: list[tuple[str, str]] = []

    async def token_for(sources: Iterable[source_credentials.PrivateSource], min_lifetime: int = 0) -> str:
        asked.extend(source.repository for source in sources)  # what the App mints is test_private_sources.py's
        return "the-apps-token"

    monkeypatch.setattr(source_credentials, "token_for", token_for)
    created = await post(MASH_UPS, _body(), ADMIN_WITH_THE_ROLE)
    assert created.status_code == 201, created.text
    assert [r.headers.get("authorization") for r in github] == ["Bearer the-apps-token"]
    # the token is asked for the entry's own repository, and for no other
    assert asked and set(asked) == {("biosimulations", "pbsim_common")}


@pytest.mark.asyncio
async def test_a_private_entrys_commit_is_not_asked_of_github_when_the_service_has_no_token(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches", access_role=PRIVATE_ROLE)
    with override_settings(github_app_id=""):
        refused = await post(MASH_UPS, _body(), ADMIN_WITH_THE_ROLE)
    assert refused.status_code == 503 and "no GitHub App" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_a_private_entry_is_no_entry_to_an_administrator_without_its_role(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, "branches", access_role=PRIVATE_ROLE)
    refused = await post(MASH_UPS, _body(), ADMIN)
    assert refused.status_code == 422 and f"no registry entry {ENTRY!r}" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


def test_a_request_names_the_entries_to_move() -> None:
    from compose_api.simulation.models import NewMashUpVersion

    with pytest.raises(ValueError, match="at least 1 item"):
        NewMashUpVersion.model_validate({"entries": {}, "with": OTHERS})
    named = NewMashUpVersion.model_validate({"entries": {ENTRY: ON_A_BRANCH}, "with": ["libvcell"]})
    assert named.with_entries == ["libvcell"]


@pytest.mark.asyncio
async def test_the_administrators_own_route_makes_a_version_of_a_branch_commit_too(
    api: FastAPI, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch's commit makes a restricted version on the route a flagged entry's commit moved by already
    (docs/plan-entry-updates.md, step 1) as well."""
    _flagged(monkeypatch, "branches")
    created = await _administrators_own_route(api, database_service, {ENTRY: ON_A_BRANCH})
    assert created.status_code == 201, created.text
    assert created.json()["restricted_to"] == ADMIN.subject


@pytest.mark.asyncio
async def test_what_the_entries_require_must_be_named_and_nothing_is_made_without_it(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mash-up is of exactly the entries named: one that needs another is a 422 that says which."""
    _flagged(monkeypatch, "branches")
    refused = await post(MASH_UPS, {"entries": {ENTRY: ON_A_BRANCH}})
    assert refused.status_code == 422, refused.text
    missing = sorted(NEEDED - {ENTRY})[0]
    assert missing in refused.json()["detail"]
    await _nothing_was_made(database_service)


@pytest.mark.asyncio
async def test_an_entry_the_manifest_does_not_flag_is_a_422_and_nothing_is_made(
    post: Post, github: list[httpx.Request], database_service: DatabaseServiceSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flagged(monkeypatch, None)
    refused = await post(MASH_UPS, _body())
    assert refused.status_code == 422 and "has no `updates`" in refused.json()["detail"]
    assert github == []
    await _nothing_was_made(database_service)


MOVED_TO_A_BRANCH = NewEnvironmentVersion(entries={ENTRY: ON_A_BRANCH})


@pytest.mark.asyncio
@pytest.mark.parametrize("restrict_to_maker", [False, True])
async def test_a_version_only_its_maker_may_run_has_a_maker(
    restrict_to_maker: bool,
    github: list[httpx.Request],
    database_service: DatabaseServiceSQL,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without one it would be a version anyone may run (`restricted_to` None): refused, not made. A commit of a
    branch is restricted whichever way the caller asks."""
    _flagged(monkeypatch, "branches")
    spec = lifecycle._mash_up_spec(lifecycle.mash_up_name(NEEDED), NEEDED)
    with pytest.raises(environment_service.VersionRequestError, match="maker"):
        await environment_service.create_composed(
            database_service,
            spec,
            MOVED_TO_A_BRANCH,
            None,
            bundled=False,
            **({"restrict_to_maker": True} if restrict_to_maker else {}),
        )
    assert await _versions(database_service) == []


def test_the_manifest_takes_branches_as_a_flag_and_no_other_word() -> None:
    entry = next(e for e in load_manifest().entries if e.id == ENTRY)
    flagged = RegistryEntry.model_validate({**entry.model_dump(), "updates": "branches"})
    assert flagged.updates == "branches"
    with pytest.raises(ValueError, match="updates"):
        RegistryEntry.model_validate({**entry.model_dump(), "updates": "everything"})


@pytest.mark.asyncio
async def test_upstream_takes_a_commit_the_repository_holds_and_says_why_it_does_not(
    github: list[httpx.Request],
) -> None:
    url = "https://github.com/biosimulations/pbsim_common"
    assert await upstream.allowed_commit(url, ON_A_BRANCH, "branches") == ON_A_BRANCH
    with pytest.raises(upstream.CommitRefusedError, match="has no commit"):
        await upstream.allowed_commit(url, NOBODY_HAS, "branches")
    with pytest.raises(upstream.CommitRefusedError, match="has no commit"):
        await upstream.allowed_commit("https://github.com/biosimulations/no-such-repo-xyz", ON_A_BRANCH, "branches")
    with pytest.raises(upstream.CommitRefusedError, match="not a GitHub repository"):
        await upstream.allowed_commit("https://gitlab.com/example/thing", ON_A_BRANCH, "branches")


@pytest.mark.asyncio
async def test_upstream_unavailable_is_not_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upstream, "transport", httpx.MockTransport(lambda request: httpx.Response(503)))
    with pytest.raises(upstream.UpstreamUnavailableError, match="503"):
        await upstream.allowed_commit("https://github.com/biosimulations/pbsim_common", ON_A_BRANCH, "branches")
