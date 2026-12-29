"""Creating environment versions (docs/plan-environment-versions.md, step 4): a shared one from its spec resolved at
a date, a prebuilt one from an image by digest. The routes in ``api/routers/registry.py`` check the administrator
role; this module decides what a request means."""

import datetime
import logging
import re
from collections.abc import Iterable
from typing import Any, NamedTuple

from compose_api.config import get_settings
from compose_api.db.database_service import DatabaseService
from compose_api.db.services.environments_db import PrivateMinutes, VersionSource
from compose_api.environments import builder, pixi, source_credentials, uv_export
from compose_api.environments.builder_tokens import RUN_MINUTES, BuilderRepository, private_minutes_since
from compose_api.registry import upstream
from compose_api.registry.access import entry_roles
from compose_api.registry.environments import Composition, EnvironmentSpec, load_environments, spec_problems
from compose_api.registry.manifest import Manifest, load_manifest
from compose_api.simulation import builds
from compose_api.simulation.models import (
    BranchCommit,
    EnvironmentExport,
    EnvironmentVersion,
    EnvironmentVersionDetail,
    NewEnvironmentVersion,
    SimulatorVersion,
    VersionState,
)
from compose_api.simulation.prebuilt import prebuilt_definition

logger = logging.getLogger(__name__)

_DIGEST = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


class VersionRequestError(ValueError):
    """The request cannot make a version of this environment (a 422)."""


class UpstreamCheckError(RuntimeError):
    """A moved entry's commit could not be checked with GitHub (a 502)."""


def environment_spec(name: str) -> EnvironmentSpec | None:
    """An environment the service knows (``environments.yaml``), whether or not this deployment pins an image."""
    return next((e for e in load_environments().environments if e.name == name), None)


def check_prebuilt(environment: EnvironmentSpec, request: NewEnvironmentVersion) -> str:
    """The image ``request`` makes a version of the prebuilt ``environment`` from, by digest; `VersionRequestError`
    when it cannot make one: an image in the builder's package too, for an administrator as for a user
    (`builder.in_package`; `create` also refuses one a builder version holds, by digest)."""
    if is_composed(environment):
        raise VersionRequestError(f"{environment.name} is composed: its versions are made by create_composed")
    if environment.kind != "prebuilt":
        raise VersionRequestError(f"{environment.name} lists no entries to compose a version from")
    if request.resolved_at is not None or request.entries:
        raise VersionRequestError(f"{environment.name} is prebuilt: a version is an image, given by digest")
    if request.image is None or not _DIGEST.match(request.image):
        raise VersionRequestError("a prebuilt version needs its image by digest: <repository>@sha256:<64 hex>")
    if builder.in_package(request.image):
        raise VersionRequestError(
            f"{request.image} is in the builder's package: images there are built from code no one reviewed, and only"
            " a builder version may use one"
        )
    return request.image


async def create(
    database_service: DatabaseService,
    environment: EnvironmentSpec,
    request: NewEnvironmentVersion,
    created_by: str | None,
    *,
    restricted_to: str | None = None,
    provenance: dict[str, Any] | None = None,
    building_cap: int | None = None,
) -> tuple[EnvironmentVersion, bool]:
    """A prebuilt environment's version ``request`` describes, its image by digest: new and `building` (True), or the
    existing one with the same image. Its image is not started here. A composed environment's versions are made by
    ``create_composed`` (the shared uv path is retired: docs/plan-environment-composition.md, D8.5). A user version
    (docs/plan-environment-versions.md, "User versions") is ``restricted_to`` its creator, records its verified
    ``provenance`` as what it was made from, and is refused while ``building_cap`` of its creator's versions are
    building (`TooManyBuildingError`). An image whose digest a builder version holds is refused, under any name: the
    same bytes, built from code no one reviewed, whatever the builder repository is configured as now."""
    image = check_prebuilt(environment, request)
    if await database_service.get_environments_db().builder_digest(image.rpartition("@")[2]):
        raise VersionRequestError(
            f"{image} is a builder version's image, by its digest: built from code no one reviewed, only a builder"
            " version may use it"
        )
    simulator = await builds.simulator_for(database_service.get_simulator_db(), prebuilt_definition(image))
    source = VersionSource(
        image=image,
        created_by=created_by,
        note=request.note,
        restricted_to=restricted_to,
        spec={"provenance": provenance} if provenance is not None else None,
    )
    return await database_service.get_environments_db().create_version(
        environment.name, environment.kind, simulator.database_id, source, building_cap=building_cap
    )


class _Move(NamedTuple):
    """One entry's requested move, checked on its face: what asking GitHub needs."""

    entry_id: str
    access_role: str | None
    git: str
    pinned: str | None  # the manifest's commit
    updates: upstream.Updates
    ref: str
    branch: str | None


def _checked_moves(
    environment: EnvironmentSpec, manifest: Manifest, requested: dict[str, str | BranchCommit], *, builder: bool = False
) -> list[_Move]:
    """Every requested move, checked on its face (``upstream.check_request``) before any is asked of GitHub: only an
    entry of this environment that the manifest flags with `updates`; for a ``builder`` version, any entry installed
    from git, at a commit on a branch of its own repository, whatever its flag (docs/plan-builder-versions.md, B2)."""
    by_id = {e.id: e for e in manifest.entries}
    asked: list[_Move] = []
    for entry_id, wanted in sorted(requested.items()):
        ref, branch = (wanted.commit, wanted.branch) if isinstance(wanted, BranchCommit) else (wanted, None)
        entry = by_id.get(entry_id)
        if entry is None or entry_id not in environment.entries:
            raise VersionRequestError(f"{environment.name} has no entry {entry_id!r}")
        if entry.install is None or entry.install.git is None:
            raise VersionRequestError(f"{entry_id!r} is not installed from git: it has no commit to move to")
        updates: upstream.Updates | None = "branches" if builder else entry.updates
        if updates is None:
            raise VersionRequestError(
                f"{entry_id!r} has no `updates` in the manifest: its commit moves by a pull request to manifest.yaml"
            )
        try:
            upstream.check_request(entry.install.git, ref, updates, branch)
        except upstream.CommitRefusedError as e:
            raise VersionRequestError(f"{entry_id}: {e}") from e
        asked.append(_Move(entry_id, entry.access_role, entry.install.git, entry.install.commit, updates, ref, branch))
    return asked


async def _moved(manifest: Manifest, asked: list[_Move]) -> tuple[Manifest, dict[str, dict[str, Any]]]:
    """The manifest with the requested entries at their new commits, and what moved (docs/plan-entry-updates.md,
    E2, E3): only to a commit GitHub says the entry's flag allows. A commit equal to the manifest's moves nothing. A
    move to a commit on a branch (`updates: branches`) is recorded with the branch's name, `branch: <name>`. ``asked``
    are the moves :func:`check_composed` checked on their face, so that one refused on its face is refused before any
    credential is minted or GitHub is asked, for it or any other."""
    moved: dict[str, dict[str, Any]] = {}
    for move in asked:
        client = None
        if move.access_role is not None:  # GitHub answers for a private repository to the service's own credential
            token = await source_credentials.token_for([source_credentials.PrivateSource(move.git, move.pinned or "")])
            client = upstream.github_client(token)
        try:
            commit = await upstream.allowed_commit(move.git, move.ref, move.updates, client, branch=move.branch)
        except upstream.CommitRefusedError as e:
            raise VersionRequestError(f"{move.entry_id}: {e}") from e
        except upstream.UpstreamUnavailableError as e:
            raise UpstreamCheckError(f"{move.entry_id}: {e}") from e
        if commit != move.pinned:
            moved[move.entry_id] = {
                "from": move.pinned or "",
                "to": commit,
                **({"branch": move.branch} if move.branch is not None else {}),
            }
    if not moved:
        return manifest, moved
    return Manifest(entries=[e.at_commit(moved[e.id]["to"]) if e.id in moved else e for e in manifest.entries]), moved


def builder_role(entry_ids: Iterable[str], manifest: Manifest) -> str | None:
    """The access role whose private builder repository builds a builder version of these entries
    (docs/plan-builder-versions.md, "Private entries"); None when every entry is public (the public builder
    repository). Refused (`VersionRequestError`) when its private entries need more than one role, whose repositories
    each hold one role's code alone, or a role this service has no private builder repository for: the public one's
    logs and package are public."""
    roles = entry_roles(entry_ids, manifest)
    if not roles:
        return None
    if len(roles) > 1:
        raise VersionRequestError(
            f"a builder version's private entries need one access role, not {len(roles)} ({', '.join(sorted(roles))}):"
            " each role's builder repository holds that role's code alone"
        )
    [role] = roles
    if not any(repository.role == role for repository in BuilderRepository.all_of(get_settings())):
        raise VersionRequestError(
            f"a builder version of a private entry is not built on this service: it has no private builder repository"
            f" for {role}, and the public one's logs and package are public"
        )
    return role


def _private_sources_readable(environment: EnvironmentSpec, manifest: Manifest) -> None:
    """Whether this deployment could ask for a token that reads the environment's private repositories, asking no one
    (`source_credentials.readable`): every one its version installs is fetched with it, wherever its commit moves.
    `source_credentials.SourceCredentialsError` says why not; GitHub's own answer is the request's."""
    wanted = set(environment.entries)
    sources = [
        source_credentials.PrivateSource(url=entry.install.git, commit=entry.install.commit or "")
        for entry in manifest.entries
        if entry.id in wanted and entry.access_role is not None and entry.install is not None and entry.install.git
    ]
    if sources:
        source_credentials.readable(sources)


def _moves_one(moved: list[str]) -> None:
    """A builder version moves at least one entry: the manifest's own commits are the shared version's."""
    if not moved:
        raise VersionRequestError(
            "no entry moves off the manifest's commit: a version of the shared commits is the shared version's to run"
        )


def is_composed(environment: EnvironmentSpec) -> bool:
    """Whether the environment is composed from registry entries (docs/plan-environment-composition.md): its versions
    are pixi locks, resolved in the background, run by compose-api's runner."""
    return bool(environment.entries)


class CheckedRequest(NamedTuple):
    """A composed version's request, checked on its face (:func:`check_composed`)."""

    composition: Composition
    manifest: Manifest
    moves: list[_Move]


def check_composed(
    environment: EnvironmentSpec, request: NewEnvironmentVersion, *, bundled: bool = True, builder: bool = False
) -> CheckedRequest:
    """Every check of a request for a composed version that asks no one (neither GitHub nor a credential): what
    :func:`create_composed` checks first, and all a client may ask before its commit is pushed. `VersionRequestError`
    says why it would be refused. A ``builder`` version's (docs/plan-builder-versions.md, B2) private entries, if any,
    have one role with a private builder repository (`builder_role`), and it moves at least one entry: a builder gives
    full commits, so a move is known before GitHub is asked."""
    if request.image is not None:
        raise VersionRequestError(
            f"{environment.name} is composed from its registry entries: give a date, not an image"
        )
    composition = load_environments().composition
    if composition is None:
        raise VersionRequestError("this service has no composition settings (environments.yaml, `composition`)")
    manifest = load_manifest()
    problems = spec_problems(environment, manifest, bundled=bundled)
    if problems:
        raise VersionRequestError("; ".join(problems))
    if builder:  # every entry it composes (`pixi.ComposedSpec.of`), before any credential is minted to ask GitHub
        builder_role(environment.entries, manifest)
    moves = _checked_moves(environment, manifest, request.entries, builder=builder)
    if builder:
        _moves_one([move.entry_id for move in moves if move.ref != move.pinned])
    _private_sources_readable(environment, manifest)
    return CheckedRequest(composition, manifest, moves)


async def create_composed(
    database_service: DatabaseService,
    environment: EnvironmentSpec,
    request: NewEnvironmentVersion,
    created_by: str | None,
    *,
    bundled: bool = True,
    restrict_to_maker: bool = False,
    builder: bool = False,
    building_cap: int | None = None,
    made_for_run: bool = False,
) -> EnvironmentVersion:
    """A new composed version, `resolving`: the environment's entries composed at a date. Nothing is locked here
    (``resolve_composed`` does, in the background); the request is checked. A mash-up (``bundled=False``) is in no
    entry's bundle, and is made with its first version if it is new.

    The version is `restricted_to` ``created_by`` when ``restrict_to_maker`` says so, and always when an entry moved to
    a commit on a branch (`updates: branches`): then only they and the environment administrators run it, until an
    administrator makes it the default. A restricted version with no maker would be one anyone may run, so it is
    refused (`VersionRequestError`), not made.

    ``made_for_run`` marks a version `lifecycle.mash_up_for` made for a run, which tells it apart from one an
    administrator made of the same entries (`lifecycle.mash_up_version`); restricted and so marked, it is held until an
    administrator makes it the default (`versions.held`).

    A ``builder`` version (docs/plan-builder-versions.md) is built by the builder workflow's run on GitHub, never here:
    it moves at least one entry, each to a commit on a branch (B2, whatever the entry's flag), so it is restricted to
    its maker; its private entries, if any, are built in their role's private builder repository (`builder_role`); and
    it is recorded with a `builder` naming that role, or empty (its run is recorded when it is dispatched), counted in
    its maker's ``building_cap``; one naming a role is refused (`PrivateMinutesSpentError`) when its run, at its
    longest, would take this month's private builds past ``builder_private_minutes_max``."""
    composition, manifest, moves = check_composed(environment, request, bundled=bundled, builder=builder)
    manifest, moved = await _moved(manifest, moves)
    restricted = restrict_to_maker or any("branch" in m for m in moved.values())
    if restricted and created_by is None:
        raise VersionRequestError("a version that only its maker and the administrators run needs a maker: sign in")
    resolved_at = request.resolved_at or datetime.datetime.now(datetime.UTC)
    spec = pixi.ComposedSpec.of(environment, manifest, composition, resolved_at)
    recorded = {
        **spec.as_json(),
        # each entry moved off its manifest commit, `{id: {"from": ..., "to": ...}}` (docs/plan-entry-updates.md, E6),
        # with `"branch": <name>` for a commit on a branch
        **({"moved": moved} if moved else {}),
        "pixi_toml": pixi.pixi_toml(spec),
        "pixi_image": composition.pixi_image,
        "runner": pixi.runner_source(),  # what it is built and rebuilt with, whatever compose-api's runner becomes
    }
    roles = entry_roles([entry.id for entry in spec.entries], manifest)
    if builder:  # its run is recorded when it is dispatched (`builder.dispatch`); until then its deadline holds
        # (`builder.watch_runs`), and it holds none of this cluster's slots. The role whose builder repository it is
        # dispatched to (`builder.start`), checked above; none for the public one
        role = builder_role(environment.entries, manifest)
        recorded["builder"] = {"role": role} if role is not None else {}
    if roles:  # a private repository's version keeps its roles, whatever the manifest says later (registry/access.py)
        recorded["access_roles"] = sorted(roles)
    if made_for_run:
        recorded["made_for_run"] = True
    sources = source_credentials.private_sources(recorded["entries"])
    if sources:  # before anything is recorded: a version its Jobs cannot fetch would only fail, and a mash-up's
        await source_credentials.token_for(sources)  # failed first version blocks its entries (lifecycle.mash_up_for)
    source = VersionSource(
        spec=recorded,
        origin="registry",
        resolved_at=spec.resolved_at.replace(tzinfo=None),  # stored as naive UTC, as a shared version's is
        created_by=created_by,
        note=request.note,
        runtime_contract=pixi.RUNTIME_CONTRACT,
        # a commit of a branch went through no default branch's review or release: only whoever made the version, and
        # the administrators, run it until an administrator makes it the default (docs/plan-environment-versions.md,
        # "User versions")
        restricted_to=created_by if restricted else None,
    )
    return await database_service.get_environments_db().create_resolving(
        environment.name,
        environment.kind,
        source,
        entries=environment.entries if environment.kind == "mash-up" else None,
        building_cap=building_cap,
        private_minutes=(
            PrivateMinutes(
                get_settings().builder_private_minutes_max,
                RUN_MINUTES,
                private_minutes_since(datetime.datetime.now(datetime.UTC)),
            )
            if builder
            else None
        ),
    )


async def resolve_composed(
    database_service: DatabaseService, version: EnvironmentVersion, suffix: str
) -> tuple[EnvironmentVersion, SimulatorVersion] | None:
    """Lock a resolving version in its Job, then give it its definition's simulator: the version, now `building`, and
    the simulator to build; None when it failed (it is `failed`, with pixi's explanation or the version it repeats)."""
    from compose_api.environments.versions import declared
    from compose_api.simulation.build_k8s import Evidence, EvidenceMissingError, LockFailedError, lock_composed

    environments_db = database_service.get_environments_db()
    recorded = version.spec or {}
    try:
        sources = source_credentials.private_sources(recorded.get("entries") or [])
        if sources and not declared(version.environment):
            # which private repositories a mash-up's lock reads, for administrators
            logger.info(
                f"{version.label}'s lock reads {', '.join(sorted({s.url for s in sources}))} with a short-lived token"
            )
        evidence = tuple(
            Evidence(
                str(e["install"]["git"]),
                str(e["install"]["commit"]),
                tuple(sorted({str(a["evidence"]) for a in e["accepted"]})),
            )
            for e in recorded.get("entries") or []
            if e.get("accepted") and (e.get("install") or {}).get("git")
        )
        text = await lock_composed(recorded["pixi_toml"], recorded["pixi_image"], suffix, sources, evidence=evidence)
    except EvidenceMissingError as e:
        await environments_db.set_failure(version.database_id, f"an accepted finding's evidence is missing:\n{e}")
        return None
    except LockFailedError as e:
        await environments_db.set_failure(version.database_id, f"its entries do not resolve together:\n{e}")
        return None
    except Exception as e:
        logger.exception(f"Locking {version.label} failed")
        await environments_db.set_failure(version.database_id, f"locking failed: {type(e).__name__}: {e}")
        return None
    lock = pixi.PixiLock(text)
    # a version is its lock and its runner: a later date that resolves to the same lock, with the same runner, is the
    # same version (its workspace differs only in its date, so its definition would not show it). A new runner is a new
    # image (its sha256 is in the definition), so a new version: how a version takes up a new runner.
    runner = str(recorded.get("runner") or pixi.runner_source())
    same = await environments_db.find_by_lock(version.environment, lock.sha256, runner)
    if same is not None and same.database_id != version.database_id:
        failure = f"it resolves to the same lock as {same.label}, with the same runner"
        await environments_db.set_failure(version.database_id, failure)
        return None
    types = list(recorded.get("types", []))
    definition = pixi.definition_of(
        recorded["pixi_toml"],
        types,
        lock,
        recorded["pixi_image"],
        runner,
        list(recorded.get("run_environment", [])),
        dict(recorded.get("image_environment", {})),
    )
    simulator = await builds.simulator_for(database_service.get_simulator_db(), definition)
    repeated = await environments_db.set_resolved(version.database_id, simulator.database_id, lock.text, lock.sha256)
    if repeated is not None:
        await environments_db.set_failure(version.database_id, f"it resolves to the same lock as {repeated.label}")
        return None
    resolved = version.model_copy(
        update={"state": VersionState.BUILDING, "simulator_id": simulator.database_id, "lock_sha256": lock.sha256}
    )
    return resolved, simulator


EXPORT_FORMATS = ("pixi", "uv", "requirements")


def export(
    version: EnvironmentVersionDetail, export_format: str | None, exports: dict[str, dict[str, str]] | None = None
) -> EnvironmentExport:
    """The files that recreate ``version`` locally: a composed version's pixi workspace and lock, or its uv project and
    lock (when it needs no conda, step 4b), or a shared one's uv lock as requirements. `VersionRequestError` when it
    has none in that format (a prebuilt image, an older version built before locks, one still resolving, or a uv form
    that needs conda)."""
    composed = version.runtime_contract == pixi.RUNTIME_CONTRACT
    chosen = export_format or ("pixi" if composed else "requirements")
    if chosen not in EXPORT_FORMATS:
        raise VersionRequestError(f"no export format {chosen!r}: one of {', '.join(EXPORT_FORMATS)}")
    if version.lock is None:
        raise VersionRequestError(f"{version.label} has no lock to export: it is {version.state}, or an image")
    if chosen == "uv" and composed:
        made = (exports or {}).get("uv")
        if made is None:
            why = (
                "it needs packages from conda-forge, which uv cannot install"
                if uv_export.needs_conda(version.spec or {})
                else "its uv form has not been made (it is made once the version resolves)"
            )
            raise VersionRequestError(f"{version.label} has no uv form: {why}")
        files = dict(made)
    elif chosen == "pixi" and composed:
        files = {"pixi.toml": str((version.spec or {}).get("pixi_toml", "")), "pixi.lock": version.lock}
    elif chosen == "requirements" and not composed:
        files = {"requirements.txt": version.lock}
    else:
        available = "pixi or uv" if composed else "requirements"
        raise VersionRequestError(f"{version.label} exports as {available}, not {chosen}")
    return EnvironmentExport(environment=version.environment, number=version.number, format=chosen, files=files)


async def export_uv(database_service: DatabaseService, version: EnvironmentVersion, suffix: str) -> bool:
    """Make and keep a resolved composed version's uv form (step 4b), if its entries need nothing from conda-forge:
    a uv project constrained to exactly what pixi locked, locked by uv in a Job, kept only if uv arrived at the same
    packages at the same versions. Whether it was kept; never fails the version."""
    from compose_api.simulation.build_k8s import uv_lock

    spec = version.spec or {}
    environments_db = database_service.get_environments_db()
    detail = await environments_db.get_by_number(version.environment, version.number)
    if detail is None or detail.lock is None or uv_export.needs_conda(spec):
        return False
    if await builder.from_builder(database_service, version):  # uv would build its entries here: its run's (B4a)
        return False
    pins = uv_export.pypi_pins(detail.lock)
    project = uv_export.pyproject(version.environment, version.number, spec, pins)
    try:
        sources = source_credentials.private_sources(spec.get("entries") or [])
        locked = await uv_lock(project, str(spec["pixi_image"]), suffix, sources)
    except Exception:
        logger.exception(f"The uv form of {version.label} could not be locked")
        return False
    differences = uv_export.differences(pins, uv_export.uv_pins(locked))
    if differences:
        logger.warning(f"The uv form of {version.label} differs from its pixi lock, so it is not kept: {differences}")
        return False
    await environments_db.set_export(version.database_id, "uv", {"pyproject.toml": project, "uv.lock": locked})
    return True


async def build_files(database_service: DatabaseService, simulator_id: int) -> dict[str, str] | None:
    """The files a composed version's definition copies in (``pixi.composed_files``), for the simulator its build is
    of; None for any other simulator (its definition is self-contained)."""
    environments_db = database_service.get_environments_db()
    version = await environments_db.of_simulator(simulator_id)
    if version is None or version.runtime_contract != pixi.RUNTIME_CONTRACT:
        return None
    detail = await environments_db.get_by_number(version.environment, version.number)
    if detail is None or detail.lock is None:
        return None
    recorded = detail.spec or {}
    runner = str(recorded.get("runner") or pixi.runner_source())
    return pixi.composed_files(str(recorded.get("pixi_toml", "")), pixi.PixiLock(detail.lock), runner)
