"""Environments and their versions (compose_api/db/tables/environment_tables.py)."""

import datetime
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, override

from sqlalchemy import ColumnElement, DateTime, Select, and_, func, literal, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from compose_api.db.tables.environment_tables import ORMComplianceRun, ORMEnvironment, ORMEnvironmentVersion
from compose_api.db.tables.simulator_tables import ORMSimulation, ORMSimulator
from compose_api.simulation.models import (
    EnvironmentVersion,
    EnvironmentVersionDetail,
    EnvironmentVersions,
    VersionRef,
    VersionState,
)

DEPLOYMENT = "deployment"  # the default is the deployment's own definition, adopted by the run path
API = "api"  # an administrator chose the default; the deployment's definition no longer overrides it


class TooManyBuildingError(Exception):
    """A user version refused: as many of its creator's versions are building as their cap allows."""

    def __init__(self, building: int, cap: int) -> None:
        super().__init__(f"{building} of your versions are building (at most {cap})")
        self.building, self.cap = building, cap


class PrivateMinutesSpentError(Exception):
    """A builder version of a private entry refused: this month's private builds have counted so many minutes that
    one more, at its longest, would pass the ceiling (docs/plan-builder-versions.md, "Private entries")."""

    def __init__(self, counted: int, ceiling: int, run: int) -> None:
        super().__init__(
            f"this month's private builds have counted {counted} of their {ceiling} minutes,"
            f" and one more may take {run}"
        )
        self.counted, self.ceiling, self.run = counted, ceiling, run


@dataclass(frozen=True)
class PrivateMinutes:
    """The minutes this month's private builds may spend together (``ceiling``), and the most one may (``run``): what
    each is counted at until its run's minutes are measured. Counted over the versions made ``since`` (aware): the
    month's start, less the longest a run made before it may still be spending (`builder_tokens.private_minutes_since`).
    """

    ceiling: int
    run: int
    since: datetime.datetime


@dataclass(frozen=True)
class VersionSource:
    """What a version is made from: a shared one's spec and lock, a prebuilt one's image."""

    image: str | None = None
    spec: dict[str, Any] | None = None
    origin: str | None = None
    resolved_at: datetime.datetime | None = None
    lock: str | None = None
    lock_sha256: str | None = None
    created_by: str | None = None
    note: str | None = None
    runtime_contract: int = 1
    restricted_to: str | None = None  # a user version's creator (docs/plan-environment-versions.md, User versions)


@dataclass(frozen=True)
class BuilderBuild:
    """What a builder version's verified report gives it (docs/plan-builder-versions.md, B4, B5): its image by digest
    and that image's simulator, the lock its run claims, and what its run read back from the image, judged."""

    simulator_id: int
    image: str
    lock: str
    lock_sha256: str
    installed: str | None
    interfaces: dict[str, Any] | None
    findings: list[dict[str, Any]] | None
    # a private build's artifact (repository, image_artifact_id, image_sha256, image_bytes), kept in spec["builder"]
    artifact: dict[str, Any] | None = None


class ReportOutcome(StrEnum):
    """What became of a builder run's report."""

    TAKEN = "taken"  # the version is `building`: its image is pulled next
    NOT_AWAITED = "not awaited"  # the version no longer awaits that run: its report was taken, or it failed
    IMAGE_HELD = "image held"  # another version of the environment holds its image: it failed


#: why a builder version whose image another version of its environment holds failed: naming no other version, since
#: a builder version may be hidden from whoever reads this one (B4)
IMAGE_HELD_FAILURE = "its image is already a version of this environment"


@dataclass(frozen=True)
class EnvironmentRecord:
    """An environment the database holds: its identity, name, kind, and (a mash-up's) entries."""

    id: int
    name: str
    kind: str
    entries: list[str] | None = None


@dataclass(frozen=True)
class VersionLink:
    """A version's id and simulator, and how it is named: what runs and simulators link to (plan-webapp-admin 5c)."""

    version_id: int
    simulator_id: int | None
    ref: VersionRef
    # the roles its spec recorded when it was made, a private repository's (compose_api.registry.access)
    access_roles: frozenset[str] = frozenset()
    restricted_to: str | None = None  # a user version's creator: whom else it is hidden from


@dataclass(frozen=True)
class ComplianceRunRecord:
    """A case's run in a version, as stored."""

    id: int
    entry: str
    case: str
    simulation_id: int | None
    state: str
    failures: list[str]


class EnvironmentsDatabaseService(ABC):
    @abstractmethod
    async def adopt_deployed(
        self,
        environment: str,
        kind: str,
        simulator_id: int,
        *,
        image: str | None = None,
        spec: dict[str, Any] | None = None,
        origin: str | None = None,
    ) -> EnvironmentVersion:
        """The version a run of ``environment`` uses when it names none. If an administrator chose the default, that
        version. Otherwise the version whose simulator is ``simulator_id`` (the deployment's own definition), made the
        default, and created as the next number, ready, when there is none."""

    @abstractmethod
    async def create_version(
        self,
        environment: str,
        kind: str,
        simulator_id: int,
        source: VersionSource,
        *,
        building_cap: int | None = None,
    ) -> tuple[EnvironmentVersion, bool]:
        """A new version, `building`, as the next number; or, with False, the existing version of the same simulator
        (the same definition, so the same lock). The default does not move. With ``building_cap``, a new user version
        (``source.restricted_to``) is refused with `TooManyBuildingError` when that many of its creator's versions are
        building, counted under a lock on the creator so that requests at the same moment cannot all pass."""

    @abstractmethod
    async def rename(self, environment: str, new_name: str) -> None:
        """Call the environment something else. Its id, and every reference to it or its versions, are unchanged."""

    @abstractmethod
    async def create_resolving(
        self,
        environment: str,
        kind: str,
        source: VersionSource,
        entries: list[str] | None = None,
        *,
        building_cap: int | None = None,
        private_minutes: PrivateMinutes | None = None,
    ) -> EnvironmentVersion:
        """A new composed version, `resolving`, as the next number, with no simulator until its lock exists
        (docs/plan-environment-composition.md, step 4). A mash-up that is new is made with it, with ``entries``, in the
        same transaction: a request that fails before this leaves no environment behind. With ``building_cap``, a
        version restricted to its creator (a builder version) is refused with `TooManyBuildingError` when that many of
        the creator's versions are resolving or building, counted as `create_version` counts them. With
        ``private_minutes``, a builder version whose record names an access role (built in that role's private builder
        repository, on the minutes its organization pays for past its plan's) is refused with
        `PrivateMinutesSpentError` when one more run, at its longest, would take this month's private builds past the
        ceiling (`private_minutes`), counted under one lock for every such request."""

    @abstractmethod
    async def private_minutes(self, run: int, since: datetime.datetime) -> int:
        """The minutes the private builder versions made ``since`` (aware), and those made
        before whose recorded run is not measured yet, have spent: each its run's measured
        minutes (`note_builder`), or ``run`` (its longest) until they are, or none for one that failed before its run
        was asked for."""

    @abstractmethod
    async def builder_runs_unmeasured(self) -> list[EnvironmentVersion]:
        """The builder versions of an access role whose run was recorded and is no longer awaited (its version ready,
        building or failed) but whose minutes are not kept yet (`note_builder`), however long ago they were made: each
        counts at its longest until then (`private_minutes`)."""

    @abstractmethod
    async def builder_runs_lost(self) -> list[EnvironmentVersion]:
        """The failed builder versions of an access role whose dispatch was sent (`asked`) but whose run is not
        recorded: its answer was lost, though GitHub may have started it (`builder.adopt_runs`); not those no longer
        looked for (`lost`), which stay counted at their longest."""

    @abstractmethod
    async def note_builder(self, version_id: int, **fields: Any) -> None:
        """Add ``fields`` to a builder version's record (its spec's `builder`): that its run was asked for (`asked`),
        or the minutes its run spent (`minutes`), measured once it ended. A field given as None is taken out."""

    @abstractmethod
    async def claim_builder_fetch(self, version_id: int) -> bool:
        """Mark a builder version's private sources fetched (`fetched`), under a lock on its row: whether this call
        did, so only the first of its run's fetches, however many at once, is given a token for them."""

    @abstractmethod
    async def set_resolved(
        self, version_id: int, simulator_id: int, lock: str, lock_sha256: str
    ) -> EnvironmentVersion | None:
        """Give a resolving version its lock and simulator, and make it `building`; or, when another version of the
        environment already has that simulator (the same lock), leave it and return that other version."""

    @abstractmethod
    async def set_failure(self, version_id: int, failure: str) -> None:
        """Mark the version `failed`, with why."""

    @abstractmethod
    async def add_compliance_run(self, version_id: int, entry: str, case: str, simulation_id: int) -> None:
        """Record a case's run in the version, `pending` (a case run again replaces its earlier run)."""

    @abstractmethod
    async def compliance_runs(self, version_id: int) -> list[ComplianceRunRecord]:
        """The version's case runs."""

    @abstractmethod
    async def set_compliance_outcome(self, run_id: int, state: str, failures: list[str]) -> None:
        """How a case's run went."""

    @abstractmethod
    async def set_findings(self, version_id: int, findings: list[dict[str, Any]]) -> None:
        """Keep what the generic compliance checks found in the version's components (step 5)."""

    @abstractmethod
    async def set_export(self, version_id: int, export_format: str, files: dict[str, str]) -> None:
        """Keep the files that recreate the version in ``export_format`` (step 4b)."""

    @abstractmethod
    async def get_exports(self, version_id: int) -> dict[str, dict[str, str]]:
        """The files kept for the version, by format ({} when none)."""

    @abstractmethod
    async def set_builder_run(self, version_id: int, run: dict[str, Any]) -> bool:
        """Keep the builder workflow's run a builder version was dispatched to, as its spec's `builder`
        (docs/plan-builder-versions.md, B4, B5): only while it is `resolving` with no run recorded, so a version is
        given one run, never a second in place of the first. Whether it was kept."""

    @abstractmethod
    async def take_builder_report(
        self, version_id: int, run_id: str, build: BuilderBuild
    ) -> tuple[ReportOutcome, EnvironmentVersion | None]:
        """Give a builder version what its run's verified report names, and make it `building`: one step, taken only
        while the version awaits that run (`resolving`, the run recorded), so a run's report is taken once however
        many are sent (docs/plan-builder-versions.md, B5). The outcome, and the version as it stands after it (None
        for one that no longer exists). When another version of the environment holds the image, the version fails
        instead, with `IMAGE_HELD_FAILURE`."""

    @abstractmethod
    async def fail_builder_run(self, version_id: int, run_id: str, failure: str) -> bool:
        """Fail a builder version, with why, while it awaits its run ``run_id``; whether it did (not once the run's
        report was taken, or the version failed)."""

    @abstractmethod
    async def builder_version_of_run(self, run_id: str) -> EnvironmentVersion | None:
        """The version dispatched to the builder workflow's run ``run_id``, in whatever state it is."""

    @abstractmethod
    async def builder_versions_awaiting(self) -> list[EnvironmentVersion]:
        """Every builder version that awaits its dispatched run's report (`resolving`, its run recorded), oldest
        first."""

    @abstractmethod
    async def builder_versions_building(self) -> list[EnvironmentVersion]:
        """Every builder version (one with a `builder` record) whose image is being pulled, `building`, oldest first."""

    @abstractmethod
    async def finish_build(self, version_id: int, state: VersionState, failure: str | None = None) -> bool:
        """End a version's build; whether it did. `failed` (with why, when given) only while it is `building`; `ready`
        (its failure cleared) while it is `building`, or `failed` by another build of it that ended first: its image
        came after all, and only a build fails a version once it is building. Of two builds of one version at once,
        one ends it `ready`; a retired version stays so."""

    @abstractmethod
    async def fail_unreported_builder_versions(self, age_seconds: int, failure: str) -> list[int]:
        """Fail, with why, every builder version (one with a `builder` record, its run recorded or not) still
        `resolving` ``age_seconds`` after it was made, in one step that takes none whose report was taken meanwhile;
        their ids."""

    @abstractmethod
    async def builder_digest(self, digest: str) -> bool:
        """Whether a builder version (one with a `builder` record) holds an image of this digest, in any repository:
        the same bytes, built from code no one reviewed (docs/plan-builder-versions.md, B4a). Asked of the record, so
        it holds whatever the builder repository is configured as now."""

    @abstractmethod
    async def held_by_builder_version(self, container_def_hash: str) -> bool:
        """Whether a builder version (one with a `builder` record) holds an image of this definition: its image is only
        ever pulled, and never read back, in this cluster (docs/plan-builder-versions.md, B4a). Asked of the
        definition, as the image on disk and the build locks are, not of one simulator: nothing stops a second
        simulator of the same definition."""

    @abstractmethod
    async def builder_artifact_of(self, container_def_hash: str) -> tuple[int, dict[str, Any]] | None:
        """The builder version holding an artifact-built image of this definition, with its artifact record (the
        version's id and ``spec["builder"]["artifact"]``), or None: the record decides the conversion path, never the
        definition's text (docs/plan-builder-versions.md, step 6)."""

    @abstractmethod
    async def consume_artifact(self, version_id: int) -> None:
        """Record that the version's artifact was converted and deleted: its image cannot be made again."""

    @abstractmethod
    async def set_state(self, version_id: int, state: VersionState) -> None: ...

    @abstractmethod
    async def set_default(self, environment: str, version_id: int) -> None:
        """Make it the default, as an administrator's choice (``default_source`` `api`): everyone's, so a user version
        made the default is no longer restricted to its creator."""

    @abstractmethod
    async def building_for(self, subject: str) -> int:
        """How many versions restricted to ``subject`` are resolving or building (``user_versions_building_max``)."""

    @abstractmethod
    async def build_again(self, version_id: int, *, building_cap: int | None = None) -> None:
        """A failed version `building` again, as its image is started again; a user version is refused, as a new one
        is, while ``building_cap`` of its creator's versions are building (`TooManyBuildingError`)."""

    @abstractmethod
    async def set_contents(self, version_id: int, installed: str | None, interfaces: dict[str, Any] | None) -> None:
        """What its image installed and provides, as read from the image (V7)."""

    @abstractmethod
    async def of_simulator(self, simulator_id: int) -> EnvironmentVersion | None:
        """A version whose simulator this is (the newest, should several environments share one)."""

    @abstractmethod
    async def get_version(self, version_id: int) -> EnvironmentVersion | None: ...

    @abstractmethod
    async def get_by_number(self, environment: str, number: int) -> EnvironmentVersionDetail | None: ...

    @abstractmethod
    async def find_by_lock(self, environment: str, lock_sha256: str, runner: str) -> EnvironmentVersion | None:
        """A version of the environment with this lock, made with this runner, that has not failed (nor, if a run's
        inference made it, been retired: an administrator may make its lock again)."""

    @abstractmethod
    async def get_default(self, environment: str) -> EnvironmentVersion | None: ...

    @abstractmethod
    async def get_default_detail(self, environment: str) -> EnvironmentVersionDetail | None: ...

    @abstractmethod
    async def ensure_mash_up(self, name: str, entries: list[str]) -> EnvironmentRecord:
        """The mash-up of ``entries`` called ``name``, made if it does not exist (D7.6)."""

    @abstractmethod
    async def environments(self) -> list[EnvironmentRecord]:
        """Every environment the database holds, by name (docs/plan-environment-composition.md, D7.9)."""

    @abstractmethod
    async def list_versions(self, environment: str) -> list[EnvironmentVersion]:
        """Newest first."""

    @abstractmethod
    async def describe(self, environment: str, kind: str) -> EnvironmentVersions:
        """Its versions and its default (an environment never seen yet has none)."""

    @abstractmethod
    async def version_links(self) -> list[VersionLink]:
        """Every version of every environment, by environment name and number."""


class EnvironmentsORMExecutor(EnvironmentsDatabaseService):
    def __init__(self, async_session_maker: async_sessionmaker[AsyncSession]):
        self.async_session_maker = async_session_maker

    @staticmethod
    def _named(environment: str) -> Select[tuple[ORMEnvironmentVersion]]:
        """The versions of the environment currently called ``environment`` (a join on its id)."""
        return (
            select(ORMEnvironmentVersion)
            .join(ORMEnvironment, ORMEnvironment.id == ORMEnvironmentVersion.environment_id)
            .where(ORMEnvironment.name == environment)
        )

    @staticmethod
    async def _default(session: AsyncSession, environment: str) -> tuple[ORMEnvironmentVersion | None, str | None]:
        """The default version and where it came from."""
        query = select(ORMEnvironmentVersion, ORMEnvironment.default_source).join(
            ORMEnvironment, ORMEnvironment.default_version_id == ORMEnvironmentVersion.id
        )
        row = (await session.execute(query.where(ORMEnvironment.name == environment))).unique().one_or_none()
        return (row[0], row[1]) if row is not None else (None, None)

    @staticmethod
    async def _lock_environment(
        session: AsyncSession, environment: str, kind: str, entries: list[str] | None = None
    ) -> ORMEnvironment:
        """One writer at a time per environment, across API processes (released at commit); its row, created if it
        is new (a mash-up's with the ``entries`` that are its identity)."""
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"environment:{environment}"))))
        new_environment = insert(ORMEnvironment).values(
            name=environment, kind=kind, **({"entries": sorted(entries)} if entries else {})
        )
        await session.execute(new_environment.on_conflict_do_nothing(index_elements=["name"]))
        query = select(ORMEnvironment).where(ORMEnvironment.name == environment).with_for_update()
        return (await session.execute(query)).scalar_one()

    @staticmethod
    async def _next_number(session: AsyncSession, environment_id: int) -> int:
        last = await session.scalar(
            select(func.max(ORMEnvironmentVersion.number)).where(ORMEnvironmentVersion.environment_id == environment_id)
        )
        return (last or 0) + 1

    @staticmethod
    async def _of_simulator(
        session: AsyncSession, environment_id: int, simulator_id: int
    ) -> ORMEnvironmentVersion | None:
        query = select(ORMEnvironmentVersion).where(
            ORMEnvironmentVersion.environment_id == environment_id, ORMEnvironmentVersion.simulator_id == simulator_id
        )
        return (await session.execute(query)).unique().scalar_one_or_none()

    @override
    async def adopt_deployed(
        self,
        environment: str,
        kind: str,
        simulator_id: int,
        *,
        image: str | None = None,
        spec: dict[str, Any] | None = None,
        origin: str | None = None,
    ) -> EnvironmentVersion:
        async with self.async_session_maker() as session, session.begin():
            current, source = await self._default(session, environment)
            if current is not None and (source == API or current.simulator_id == simulator_id):
                return current.to_environment_version()  # every run but the first after a deploy
            env = await self._lock_environment(session, environment, kind)
            if env.default_source == API and env.default_version_id is not None:
                chosen = await session.get(ORMEnvironmentVersion, env.default_version_id)
                if chosen is not None:  # chosen while this one waited for the lock
                    return chosen.to_environment_version()
            version = await self._of_simulator(session, env.id, simulator_id)
            if version is None:
                version = ORMEnvironmentVersion(
                    environment_id=env.id,
                    env=env,
                    number=await self._next_number(session, env.id),
                    state=VersionState.READY.value,
                    simulator_id=simulator_id,
                    image=image,
                    spec=spec,
                    origin=origin,
                )
                session.add(version)
                await session.flush()
            if env.default_version_id != version.id:
                env.default_version_id = version.id
                env.default_source = DEPLOYMENT
            await session.flush()
            await session.refresh(version)
            return version.to_environment_version()

    @override
    async def create_version(
        self,
        environment: str,
        kind: str,
        simulator_id: int,
        source: VersionSource,
        *,
        building_cap: int | None = None,
    ) -> tuple[EnvironmentVersion, bool]:
        async with self.async_session_maker() as session, session.begin():
            env = await self._lock_environment(session, environment, kind)
            existing = await self._of_simulator(session, env.id, simulator_id)
            if existing is not None:
                return existing.to_environment_version(), False
            if building_cap is not None and source.restricted_to is not None:
                await self._within_cap(session, source.restricted_to, building_cap)
            version = ORMEnvironmentVersion(
                environment_id=env.id,
                env=env,
                number=await self._next_number(session, env.id),
                state=VersionState.BUILDING.value,
                simulator_id=simulator_id,
                image=source.image,
                spec=source.spec,
                origin=source.origin,
                resolved_at=source.resolved_at,
                lock=source.lock,
                lock_sha256=source.lock_sha256,
                created_by=source.created_by,
                note=source.note,
                runtime_contract=source.runtime_contract,
                restricted_to=source.restricted_to,
            )
            session.add(version)
            await session.flush()
            await session.refresh(version)
            return version.to_environment_version(), True

    @override
    async def rename(self, environment: str, new_name: str) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironment).where(ORMEnvironment.name == environment).values(name=new_name)
            if (await session.execute(query)).rowcount == 0:  # type: ignore[attr-defined]
                raise LookupError(f"no environment {environment!r}")

    @override
    async def create_resolving(
        self,
        environment: str,
        kind: str,
        source: VersionSource,
        entries: list[str] | None = None,
        *,
        building_cap: int | None = None,
        private_minutes: PrivateMinutes | None = None,
    ) -> EnvironmentVersion:
        async with self.async_session_maker() as session, session.begin():
            env = await self._lock_environment(session, environment, kind, entries)
            if building_cap is not None and source.restricted_to is not None:
                await self._within_cap(session, source.restricted_to, building_cap)
            if private_minutes is not None and ((source.spec or {}).get("builder") or {}).get("role") is not None:
                await self._within_private_minutes(session, private_minutes)
            version = ORMEnvironmentVersion(
                environment_id=env.id,
                env=env,
                number=await self._next_number(session, env.id),
                state=VersionState.RESOLVING.value,
                simulator_id=None,
                spec=source.spec,
                origin=source.origin,
                resolved_at=source.resolved_at,
                runtime_contract=source.runtime_contract,
                created_by=source.created_by,
                note=source.note,
                restricted_to=source.restricted_to,
            )
            session.add(version)
            await session.flush()
            await session.refresh(version)
            return version.to_environment_version()

    @override
    async def set_resolved(
        self, version_id: int, simulator_id: int, lock: str, lock_sha256: str
    ) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session, session.begin():
            version = await session.get(ORMEnvironmentVersion, version_id)
            if version is None:
                raise LookupError(f"no environment version {version_id}")
            await self._lock_environment(session, version.env.name, version.env.kind)
            existing = await self._of_simulator(session, version.environment_id, simulator_id)
            if existing is not None and existing.id != version_id:
                return existing.to_environment_version()
            version.simulator_id = simulator_id
            version.lock = lock
            version.lock_sha256 = lock_sha256
            version.state = VersionState.BUILDING.value
            return None

    @override
    async def set_failure(self, version_id: int, failure: str) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id)
            await session.execute(query.values(state=VersionState.FAILED.value, failure=failure))

    @override
    async def add_compliance_run(self, version_id: int, entry: str, case: str, simulation_id: int) -> None:
        async with self.async_session_maker() as session, session.begin():
            row = {"environment_version_id": version_id, "entry": entry, "case": case, "simulation_id": simulation_id}
            statement = insert(ORMComplianceRun).values(**row, state="pending", failures=[])
            await session.execute(
                statement.on_conflict_do_update(
                    constraint="uq_compliance_run_case",
                    set_={"simulation_id": simulation_id, "state": "pending", "failures": [], "updated_at": func.now()},
                )
            )

    @override
    async def compliance_runs(self, version_id: int) -> list[ComplianceRunRecord]:
        async with self.async_session_maker() as session:
            query = (
                select(ORMComplianceRun)
                .where(ORMComplianceRun.environment_version_id == version_id)
                .order_by(ORMComplianceRun.entry, ORMComplianceRun.case)
            )
            return [
                ComplianceRunRecord(r.id, r.entry, r.case, r.simulation_id, r.state, list(r.failures or []))
                for r in (await session.execute(query)).scalars()
            ]

    @override
    async def set_compliance_outcome(self, run_id: int, state: str, failures: list[str]) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMComplianceRun).where(ORMComplianceRun.id == run_id)
            await session.execute(query.values(state=state, failures=failures, updated_at=func.now()))

    @override
    async def set_findings(self, version_id: int, findings: list[dict[str, Any]]) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id)
            await session.execute(query.values(findings=findings))

    @override
    async def set_export(self, version_id: int, export_format: str, files: dict[str, str]) -> None:
        async with self.async_session_maker() as session, session.begin():
            version = await session.get(ORMEnvironmentVersion, version_id)
            if version is None:
                raise LookupError(f"no environment version {version_id}")
            version.exports = {**(version.exports or {}), export_format: files}

    @override
    async def get_exports(self, version_id: int) -> dict[str, dict[str, str]]:
        async with self.async_session_maker() as session:
            version = await session.get(ORMEnvironmentVersion, version_id)
            return dict(version.exports or {}) if version is not None else {}

    @override
    async def set_builder_run(self, version_id: int, run: dict[str, Any]) -> bool:
        async with self.async_session_maker() as session, session.begin():
            # its row locked while its spec is read and written: no other writer's change is lost (its own row only:
            # the environment it loads with comes through an outer join, which cannot be locked)
            version = await session.get(
                ORMEnvironmentVersion, version_id, with_for_update={"of": ORMEnvironmentVersion}
            )
            if version is None:
                raise LookupError(f"no environment version {version_id}")
            recorded = (version.spec or {}).get("builder") or {}
            if version.state != VersionState.RESOLVING.value or "run_id" in recorded:
                return False
            version.spec = {**(version.spec or {}), "builder": run}
            return True

    @staticmethod
    def _awaits(run_id: str) -> ColumnElement[bool]:
        """The condition on a version that awaits the builder run ``run_id``: resolving, with that run recorded."""
        return and_(
            ORMEnvironmentVersion.state == VersionState.RESOLVING.value,
            ORMEnvironmentVersion.spec["builder"]["run_id"].astext == run_id,
        )

    @override
    async def take_builder_report(
        self, version_id: int, run_id: str, build: BuilderBuild
    ) -> tuple[ReportOutcome, EnvironmentVersion | None]:
        async with self.async_session_maker() as session, session.begin():
            found = await session.get(ORMEnvironmentVersion, version_id)
            if found is None:
                return ReportOutcome.NOT_AWAITED, None
            # the environment's row first, then the version's, the order every writer of both takes them in: by its id,
            # as a rename may change its name (by name, a lock would make a new environment under the old one)
            environment = select(ORMEnvironment.id).where(ORMEnvironment.id == found.environment_id)
            await session.execute(environment.with_for_update())
            query = (
                select(ORMEnvironmentVersion)
                .where(ORMEnvironmentVersion.id == version_id, self._awaits(run_id))
                .with_for_update(of=ORMEnvironmentVersion)
                .execution_options(populate_existing=True)
            )
            version = (await session.execute(query)).unique().scalar_one_or_none()
            if version is None:
                await session.refresh(found)
                return ReportOutcome.NOT_AWAITED, found.to_environment_version()
            held = await self._of_simulator(session, version.environment_id, build.simulator_id)
            if held is not None:
                version.state, version.failure = VersionState.FAILED.value, IMAGE_HELD_FAILURE
                await session.flush()
                return ReportOutcome.IMAGE_HELD, version.to_environment_version()
            version.simulator_id, version.image = build.simulator_id, build.image
            version.lock, version.lock_sha256 = build.lock, build.lock_sha256
            version.installed, version.interfaces, version.findings = build.installed, build.interfaces, build.findings
            if build.artifact is not None:
                builder = {**(version.spec or {}).get("builder", {}), "artifact": build.artifact}
                version.spec = {**(version.spec or {}), "builder": builder}
            version.state = VersionState.BUILDING.value
            await session.flush()
            return ReportOutcome.TAKEN, version.to_environment_version()

    @override
    async def fail_builder_run(self, version_id: int, run_id: str, failure: str) -> bool:
        async with self.async_session_maker() as session, session.begin():
            query = (
                update(ORMEnvironmentVersion)
                .where(ORMEnvironmentVersion.id == version_id, self._awaits(run_id))
                .values(state=VersionState.FAILED.value, failure=failure)
            )
            return bool((await session.execute(query)).rowcount)  # type: ignore[attr-defined]

    @override
    async def builder_version_of_run(self, run_id: str) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session:
            query = select(ORMEnvironmentVersion).where(
                ORMEnvironmentVersion.spec["builder"]["run_id"].astext == run_id
            )
            # one at most: a run is dispatched for one version, so two holding its id is a fault, raised, never an
            # answer the database's row order picks
            version = (await session.execute(query)).unique().scalar_one_or_none()
            return version.to_environment_version() if version is not None else None

    @override
    async def builder_versions_awaiting(self) -> list[EnvironmentVersion]:
        async with self.async_session_maker() as session:
            query = (
                select(ORMEnvironmentVersion)
                .where(
                    ORMEnvironmentVersion.state == VersionState.RESOLVING.value,
                    ORMEnvironmentVersion.spec["builder"].has_key("run_id"),
                )
                .order_by(ORMEnvironmentVersion.id)
            )
            return [v.to_environment_version() for v in (await session.execute(query)).unique().scalars()]

    @override
    async def builder_versions_building(self) -> list[EnvironmentVersion]:
        async with self.async_session_maker() as session:
            query = (
                select(ORMEnvironmentVersion)
                .where(
                    ORMEnvironmentVersion.state == VersionState.BUILDING.value,
                    ORMEnvironmentVersion.spec.has_key("builder"),
                )
                .order_by(ORMEnvironmentVersion.id)
            )
            return [v.to_environment_version() for v in (await session.execute(query)).unique().scalars()]

    @override
    async def finish_build(self, version_id: int, state: VersionState, failure: str | None = None) -> bool:
        if state == VersionState.READY:
            ending = [VersionState.BUILDING.value, VersionState.FAILED.value]
            ended: dict[str, Any] = {"state": state.value, "failure": None}
        else:
            ending = [VersionState.BUILDING.value]
            ended = {"state": state.value} if failure is None else {"state": state.value, "failure": failure}
        async with self.async_session_maker() as session, session.begin():
            query = (
                update(ORMEnvironmentVersion)
                .where(ORMEnvironmentVersion.id == version_id, ORMEnvironmentVersion.state.in_(ending))
                .values(**ended)
                .returning(ORMEnvironmentVersion.id)
            )
            return (await session.execute(query)).first() is not None

    @override
    async def fail_unreported_builder_versions(self, age_seconds: int, failure: str) -> list[int]:
        async with self.async_session_maker() as session, session.begin():
            made_before = func.localtimestamp() - func.make_interval(0, 0, 0, 0, 0, 0, age_seconds)
            query = (
                update(ORMEnvironmentVersion)
                .where(
                    ORMEnvironmentVersion.state == VersionState.RESOLVING.value,
                    ORMEnvironmentVersion.spec.has_key("builder"),
                    ORMEnvironmentVersion.created_at < made_before,
                )
                .values(state=VersionState.FAILED.value, failure=failure)
                .returning(ORMEnvironmentVersion.id)
            )
            return list((await session.execute(query)).scalars())

    @override
    async def builder_digest(self, digest: str) -> bool:
        async with self.async_session_maker() as session:
            query = select(ORMEnvironmentVersion.id).where(
                ORMEnvironmentVersion.image.endswith(f"@{digest}", autoescape=True),
                ORMEnvironmentVersion.spec.has_key("builder"),
            )
            return (await session.execute(query.limit(1))).first() is not None

    @override
    async def held_by_builder_version(self, container_def_hash: str) -> bool:
        async with self.async_session_maker() as session:
            query = (
                select(ORMEnvironmentVersion.id)
                .join(ORMSimulator, ORMSimulator.id == ORMEnvironmentVersion.simulator_id)
                .where(
                    ORMSimulator.container_def_hash == container_def_hash,
                    ORMEnvironmentVersion.spec.has_key("builder"),
                )
            )
            return (await session.execute(query.limit(1))).first() is not None

    @override
    async def builder_artifact_of(self, container_def_hash: str) -> tuple[int, dict[str, Any]] | None:
        async with self.async_session_maker() as session:
            query = (
                select(ORMEnvironmentVersion.id, ORMEnvironmentVersion.state, ORMEnvironmentVersion.spec)
                .join(ORMSimulator, ORMSimulator.id == ORMEnvironmentVersion.simulator_id)
                .where(
                    ORMSimulator.container_def_hash == container_def_hash,
                    ORMEnvironmentVersion.spec.has_key("builder"),
                )
                .order_by(ORMEnvironmentVersion.id.desc())
            )
            rows = [
                (version_id, state, (spec or {}).get("builder", {}).get("artifact"))
                for version_id, state, spec in (await session.execute(query)).all()
            ]
        held = [(version_id, artifact) for version_id, _state, artifact in rows if artifact is not None]
        # the newest version that is not failed or retired first: a retired version's image is kept, but it is not the
        # one a new run should be made from
        live = [
            (version_id, artifact)
            for version_id, state, artifact in rows
            if artifact is not None and state not in (VersionState.FAILED.value, VersionState.RETIRED.value)
        ]
        chosen = live or held
        return chosen[0] if chosen else None

    @override
    async def consume_artifact(self, version_id: int) -> None:
        async with self.async_session_maker() as session, session.begin():
            version = await session.get(ORMEnvironmentVersion, version_id, with_for_update=True)
            if version is None or version.spec is None or "artifact" not in version.spec.get("builder", {}):
                raise RuntimeError(f"version {version_id} has no artifact to consume")
            artifact = {**version.spec["builder"]["artifact"], "consumed": True}
            version.spec = {**version.spec, "builder": {**version.spec["builder"], "artifact": artifact}}

    @override
    async def set_state(self, version_id: int, state: VersionState) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id)
            await session.execute(query.values(state=state.value))

    @override
    async def set_default(self, environment: str, version_id: int) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironment).where(ORMEnvironment.name == environment)
            await session.execute(query.values(default_version_id=version_id, default_source=API))
            # the default is everyone's: a user version made the default is no longer its creator's alone
            promoted = update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id)
            await session.execute(promoted.values(restricted_to=None))

    @override
    async def building_for(self, subject: str) -> int:
        async with self.async_session_maker() as session:
            return await self._building_for(session, subject)

    @override
    async def build_again(self, version_id: int, *, building_cap: int | None = None) -> None:
        async with self.async_session_maker() as session, session.begin():
            row = ORMEnvironmentVersion.id == version_id
            subject = await session.scalar(select(ORMEnvironmentVersion.restricted_to).where(row))
            if building_cap is not None and subject is not None:
                await self._lock_creator(session, subject)
            # read under the lock: what a request at the same moment started is neither counted nor started again
            if await session.scalar(select(ORMEnvironmentVersion.state).where(row)) != VersionState.FAILED.value:
                return
            if building_cap is not None and subject is not None:
                await self._within_cap(session, subject, building_cap)
            await session.execute(update(ORMEnvironmentVersion).where(row).values(state=VersionState.BUILDING.value))

    @classmethod
    async def _within_private_minutes(cls, session: AsyncSession, budget: PrivateMinutes) -> None:
        """`PrivateMinutesSpentError` when one more private run, at its longest, would pass the month's ceiling. Counted
        under one lock held until the transaction ends, so requests at the same moment take turns and each counts the
        version the one before it made."""
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext("builder-private-minutes"))))
        counted = await cls._private_minutes(session, budget.run, budget.since)
        if counted + budget.run > budget.ceiling:
            raise PrivateMinutesSpentError(counted, budget.ceiling, budget.run)

    @staticmethod
    async def _private_minutes(session: AsyncSession, run: int, since: datetime.datetime) -> int:
        rows = await session.execute(
            select(ORMEnvironmentVersion.spec, ORMEnvironmentVersion.state).where(
                ORMEnvironmentVersion.spec.has_key("builder"), _counted_since(since)
            )
        )
        counted = 0
        for spec, state in rows:
            record = spec["builder"] or {}
            if record.get("role") is None:  # the public builder repository's runs spend no paid minutes
                continue
            if "minutes" in record:
                counted += int(record["minutes"])
            elif "run_id" in record or "asked" in record or state != VersionState.FAILED.value:
                counted += run  # its run may be running, or may yet be started: at its longest until measured
        return counted

    @override
    async def private_minutes(self, run: int, since: datetime.datetime) -> int:
        async with self.async_session_maker() as session:
            return await self._private_minutes(session, run, since)

    @override
    async def builder_runs_unmeasured(self) -> list[EnvironmentVersion]:
        async with self.async_session_maker() as session:
            rows = await session.scalars(
                select(ORMEnvironmentVersion).where(
                    ORMEnvironmentVersion.spec.has_key("builder"),
                    ORMEnvironmentVersion.state != VersionState.RESOLVING.value,
                    _unmeasured(),
                )
            )
            return [row.to_environment_version() for row in rows]

    @override
    async def builder_runs_lost(self) -> list[EnvironmentVersion]:
        builder = ORMEnvironmentVersion.spec["builder"]
        async with self.async_session_maker() as session:
            rows = await session.scalars(
                select(ORMEnvironmentVersion).where(
                    ORMEnvironmentVersion.spec.has_key("builder"),
                    ORMEnvironmentVersion.state == VersionState.FAILED.value,
                    builder["role"].astext.is_not(None),
                    builder.has_key("asked"),
                    not_(builder.has_key("run_id")),
                    not_(builder.has_key("lost")),
                )
            )
            return [row.to_environment_version() for row in rows]

    @override
    async def note_builder(self, version_id: int, **fields: Any) -> None:
        async with self.async_session_maker() as session, session.begin():
            version = await session.get(
                ORMEnvironmentVersion, version_id, with_for_update={"of": ORMEnvironmentVersion}
            )
            if version is None:
                raise LookupError(f"no environment version {version_id}")
            recorded = {**((version.spec or {}).get("builder") or {}), **fields}
            builder = {key: value for key, value in recorded.items() if value is not None}
            version.spec = {**(version.spec or {}), "builder": builder}

    @override
    async def claim_builder_fetch(self, version_id: int) -> bool:
        async with self.async_session_maker() as session, session.begin():
            version = await session.get(
                ORMEnvironmentVersion, version_id, with_for_update={"of": ORMEnvironmentVersion}
            )
            if version is None:
                raise LookupError(f"no environment version {version_id}")
            builder = (version.spec or {}).get("builder") or {}
            if builder.get("fetched"):
                return False
            version.spec = {**(version.spec or {}), "builder": {**builder, "fetched": True}}
            return True

    @staticmethod
    async def _lock_creator(session: AsyncSession, subject: str) -> None:
        """A lock on ``subject``'s user versions until the transaction ends (taken again in it, it is still held)."""
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"user-versions:{subject}"))))

    @classmethod
    async def _within_cap(cls, session: AsyncSession, subject: str, cap: int) -> None:
        """`TooManyBuildingError` when ``cap`` of ``subject``'s user versions are building. The count is taken under a
        lock on ``subject`` held until the transaction ends, so one creator's requests at the same moment take turns and
        each counts what the one before it started."""
        await cls._lock_creator(session, subject)
        building = await cls._building_for(session, subject)
        if building >= cap:
            raise TooManyBuildingError(building, cap)

    @staticmethod
    async def _building_for(session: AsyncSession, subject: str) -> int:
        count = await session.scalar(
            select(func.count())
            .select_from(ORMEnvironmentVersion)
            .where(
                ORMEnvironmentVersion.restricted_to == subject,
                # a builder version is resolving while its run builds it on GitHub (docs/plan-builder-versions.md, B8)
                ORMEnvironmentVersion.state.in_([VersionState.RESOLVING.value, VersionState.BUILDING.value]),
            )
        )
        return int(count or 0)

    @override
    async def set_contents(self, version_id: int, installed: str | None, interfaces: dict[str, Any] | None) -> None:
        async with self.async_session_maker() as session, session.begin():
            query = update(ORMEnvironmentVersion).where(ORMEnvironmentVersion.id == version_id)
            await session.execute(query.values(installed=installed, interfaces=interfaces))

    @override
    async def of_simulator(self, simulator_id: int) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session:
            query = (
                select(ORMEnvironmentVersion)
                .where(ORMEnvironmentVersion.simulator_id == simulator_id)
                .order_by(ORMEnvironmentVersion.id.desc())
                .limit(1)
            )
            version = (await session.execute(query)).unique().scalar_one_or_none()
            return version.to_environment_version() if version is not None else None

    @override
    async def get_version(self, version_id: int) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session:
            version = await session.get(ORMEnvironmentVersion, version_id)
            return version.to_environment_version() if version is not None else None

    @override
    async def get_by_number(self, environment: str, number: int) -> EnvironmentVersionDetail | None:
        async with self.async_session_maker() as session:
            query = self._named(environment).where(ORMEnvironmentVersion.number == number)
            version = (await session.execute(query)).unique().scalar_one_or_none()
            return version.to_environment_version_detail() if version is not None else None

    @override
    async def find_by_lock(self, environment: str, lock_sha256: str, runner: str) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session:
            # a failed version is no version: the same lock may be made again (its build retried); a version that
            # recorded no runner never matches one that did
            query = self._named(environment).where(
                ORMEnvironmentVersion.lock_sha256 == lock_sha256,
                ORMEnvironmentVersion.spec["runner"].astext == runner,
                ORMEnvironmentVersion.state != VersionState.FAILED.value,
                not_(
                    and_(
                        ORMEnvironmentVersion.state == VersionState.RETIRED.value,
                        ORMEnvironmentVersion.spec.has_key("made_for_run"),
                    )
                ),
                # a builder version's lock is its run's claim (docs/plan-builder-versions.md, B4): nobody is refused,
                # or handed a version, by a lock a builder claims
                not_(ORMEnvironmentVersion.spec.has_key("builder")),
            )
            version = (await session.execute(query.limit(1))).unique().scalar_one_or_none()
            return version.to_environment_version() if version is not None else None

    @override
    async def get_default(self, environment: str) -> EnvironmentVersion | None:
        async with self.async_session_maker() as session:
            version, _ = await self._default(session, environment)
            return version.to_environment_version() if version is not None else None

    @override
    async def get_default_detail(self, environment: str) -> EnvironmentVersionDetail | None:
        async with self.async_session_maker() as session:
            version, _ = await self._default(session, environment)
            return version.to_environment_version_detail() if version is not None else None

    @override
    async def ensure_mash_up(self, name: str, entries: list[str]) -> EnvironmentRecord:
        async with self.async_session_maker() as session, session.begin():
            row = insert(ORMEnvironment).values(name=name, kind="mash-up", entries=sorted(entries))
            await session.execute(row.on_conflict_do_nothing(index_elements=["name"]))
            env = (await session.execute(select(ORMEnvironment).where(ORMEnvironment.name == name))).scalar_one()
            return EnvironmentRecord(id=env.id, name=env.name, kind=env.kind, entries=env.entries)

    @override
    async def environments(self) -> list[EnvironmentRecord]:
        async with self.async_session_maker() as session:
            rows = (await session.execute(select(ORMEnvironment).order_by(ORMEnvironment.name))).scalars()
            return [EnvironmentRecord(id=e.id, name=e.name, kind=e.kind, entries=e.entries) for e in rows]

    @override
    async def list_versions(self, environment: str) -> list[EnvironmentVersion]:
        async with self.async_session_maker() as session:
            query = self._named(environment).order_by(ORMEnvironmentVersion.number.desc())
            versions = [v.to_environment_version() for v in (await session.execute(query)).unique().scalars()]
            # when a run last used each one (D7.8), read from the runs rather than written by each of them
            rows = await session.execute(
                select(ORMSimulation.environment_version_id, func.max(ORMSimulation.created_at))
                .where(ORMSimulation.environment_version_id.in_([v.database_id for v in versions]))
                .group_by(ORMSimulation.environment_version_id)
            )
            last_used: dict[int | None, datetime.datetime] = dict(rows.tuples().all())
        return [v.model_copy(update={"last_used_at": last_used.get(v.database_id)}) for v in versions]

    @override
    async def version_links(self) -> list[VersionLink]:
        query = (
            select(
                ORMEnvironmentVersion.id,
                ORMEnvironmentVersion.simulator_id,
                ORMEnvironment.name,
                ORMEnvironmentVersion.number,
                ORMEnvironmentVersion.spec["access_roles"],
                ORMEnvironmentVersion.restricted_to,
            )
            .join(ORMEnvironment, ORMEnvironment.id == ORMEnvironmentVersion.environment_id)
            .order_by(ORMEnvironment.name, ORMEnvironmentVersion.number)
        )
        async with self.async_session_maker() as session:
            rows = (await session.execute(query)).tuples().all()
        return [
            VersionLink(v, sim, VersionRef(environment=name, number=n), frozenset(roles or ()), restricted)
            for v, sim, name, n, roles, restricted in rows
        ]

    @override
    async def describe(self, environment: str, kind: str) -> EnvironmentVersions:
        async with self.async_session_maker() as session:
            default, source = await self._default(session, environment)
        return EnvironmentVersions(
            environment=environment,
            kind=kind,
            default=default.number if default is not None else None,
            default_source=source or DEPLOYMENT,
            versions=await self.list_versions(environment),
        )


def _counted_since(since: datetime.datetime) -> ColumnElement[bool]:
    """A builder version made ``since`` (aware), or one made before whose recorded run is not measured yet: a run may
    wait in GitHub's queue past any bound, and is counted until it ended and was measured. ``since`` is compared with
    `created_at` (the database session's local time, `now()`) in that time zone, whichever it is."""
    local = func.timezone(func.current_setting("TimeZone"), literal(since, DateTime(timezone=True)))
    return or_(ORMEnvironmentVersion.created_at >= local, _unmeasured())


def _unmeasured() -> ColumnElement[bool]:
    """A builder version of an access role whose run was recorded, its minutes not kept yet (`note_builder`)."""
    builder = ORMEnvironmentVersion.spec["builder"]
    return and_(builder["role"].astext.is_not(None), builder.has_key("run_id"), not_(builder.has_key("minutes")))
