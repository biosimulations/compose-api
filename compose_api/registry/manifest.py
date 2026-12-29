"""The simulator registry manifest: the components this service will run, and how far each has been checked.

The manifest is a versioned file in this package, reviewed by pull request, and read at call time. It is the
registry of record described by strategy decision 5; the database tables that predate it are not consulted.
"""

import enum
import functools
import re
from pathlib import Path, PurePosixPath
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from compose_api.config import DEFAULT_ROLE

# The variables a composed image sets itself (environments/pixi.py's definition and OCI recipe), which an entry's
# `image_environment` cannot set; and PATH, which Apptainer treats apart when it converts an OCI image
IMAGE_SETS = frozenset({
    "COMPOSE_RUNNER_TYPES",
    "COMPOSE_RUNNER_ENV_PREFIXES",
    "LD_LIBRARY_PATH",
    "TMPDIR",
    "MPLCONFIGDIR",
    "XDG_CACHE_HOME",
    "BIGRAPH_SCHEMA_CACHE_DIR",
    "PATH",
})

_MANIFEST_PATH = Path(__file__).parent / "manifest.yaml"
# Generated from the vivarium-collective catalog by `python -m compose_api.registry.catalog`: every wrapper, at
# level `listed`. An entry in manifest.yaml takes precedence over one here with the same id.
CATALOG_PATH = Path(__file__).parent / "catalog.yaml"

# The bundle the service currently runs every composite in. See strategy decision 5, "registry_env is the first
# bundle, and a stopgap".
SERVICE_BUNDLE = "registry_env"


class CurationLevel(enum.StrEnum):
    """The curation ladder, lowest first. Order matters: comparisons use the declaration order."""

    LISTED = "listed"
    INSTALLABLE = "installable"
    TESTED = "tested"
    VALIDATED = "validated"
    CURATED = "curated"

    @property
    def rank(self) -> int:
        return list(CurationLevel).index(self)

    def at_least(self, other: "CurationLevel") -> bool:
        return self.rank >= other.rank


# The lowest level the service will run on HPC (goal G6).
HPC_MINIMUM_LEVEL = CurationLevel.TESTED


_COMMIT = re.compile(r"[0-9a-f]{40}")  # fullmatch: `$` accepts a trailing newline
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# a wheel by https URL, with nothing a definition's shell line or a TOML string would have to escape
_WHEEL_URL = re.compile(r"^https://[^\s'\"#?]+/(?P<file>[^/\s'\"#?]+\.whl)$")


class Install(BaseModel):
    """How an entry is installed into a composed environment (docs/plan-environment-composition.md, C2): a release
    from PyPI, a git repository at a full commit, or a wheel by URL and its sha256 (7c-2: one no index publishes, such
    as Smoldyn built for VCell), with any extras."""

    pypi: str | None = None
    version: str | None = None
    git: str | None = None
    commit: str | None = None
    url: str | None = None
    sha256: str | None = None
    extras: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_source_pinned(self) -> "Install":
        if [self.pypi, self.git, self.url].count(None) != 2:
            raise ValueError("an install names exactly one of `pypi`, `git` and `url`")
        if self.url is not None:
            if not _WHEEL_URL.match(self.url):
                raise ValueError(f"`url: {self.url}` must be an https URL of a `.whl`, with no query or fragment")
            if not (self.sha256 and _SHA256.match(self.sha256)):
                raise ValueError(f"`url: {self.url}` needs the wheel's `sha256`: pixi checks no hash of its own")
        elif self.sha256 is not None:
            raise ValueError("`sha256` is for a `url` install")
        if self.pypi is not None and not self.version:
            raise ValueError(f"`pypi: {self.pypi}` needs its exact `version`")
        if self.git is not None and not (self.commit and _COMMIT.fullmatch(self.commit)):
            raise ValueError(f"`git: {self.git}` needs a full 40-character `commit`, never a branch")
        return self

    @property
    def name(self) -> str:
        """The distribution's name, normalized, from PyPI's name, the repository's, or the wheel's file name."""
        if self.url is not None:
            match = _WHEEL_URL.match(self.url)
            raw = match.group("file").split("-", 1)[0] if match else self.url
        else:
            raw = self.pypi or (self.git or "").rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]
        return re.sub(r"[-_.]+", "-", raw).lower()


class AcceptedFinding(BaseModel):
    """A generic check's failure the entry's reviewers accept for one of its components (docs/registry-onboarding.md,
    "Accepted findings"): the component is admitted, and the finding stays on the version's record, marked accepted.
    ``evidence`` is a test in the entry's own repository, at its pinned commit, showing why the check's concern does not
    apply there."""

    component: str
    # the checks a reason can answer for: a Step whose outputs add, and cannot fire twice in a tick; and what the
    # source scan reports (registry/config_scan.py). A class that does not import (module-imports), source that cannot
    # be scanned or a missing solver is never admitted.
    check: Literal["step-outputs-replace", "config-driven-exec", "unsafe-deserialization"]
    reason: str
    evidence: str

    @model_validator(mode="after")
    def _said(self) -> "AcceptedFinding":
        if not self.reason.strip() or not self.evidence.strip():
            raise ValueError(f"an accepted finding for {self.component} needs a reason and its evidence (a test)")
        path = PurePosixPath(self.evidence)
        if not path.parts or path.is_absolute() or str(path) != self.evidence or ".." in path.parts:
            raise ValueError(
                f"the evidence for {self.component} is a file's path in its repository (tests/test_x.py), not "
                f"{self.evidence!r}"
            )
        return self


class RegistryEntry(BaseModel):
    id: str
    package: str
    source: str
    # a `component` provides process classes (its module roots) and is what admission and compliance are about; a
    # `library` is installed for a component's sake (an engine, or a pin on a component's floating dependency); a
    # `core` entry is classes of the engine every composed environment installs (`composition.core` in
    # environments.yaml), so it is provided by every composed version and mash-up without being listed or installed,
    # and by the prebuilt images its `bundles` name (docs/plan-environment-composition.md, 7c-1)
    kind: Literal["component", "library", "core"] = "component"
    version: str | None = None
    commit: str | None = None
    module_roots: list[str] = Field(default_factory=list)
    level: CurationLevel
    bundles: list[str] = Field(default_factory=list)
    install: Install | None = None
    # conda-forge requirements, name -> version spec, for what PyPI cannot supply (MPI, PETSc, a C++ engine)
    conda: dict[str, str] = Field(default_factory=dict)
    # type tables the runner registers before a run, `module:attribute` (pbsim_common:standard_types)
    types: list[str] = Field(default_factory=list)
    # prefixes of the environment variables a document may set for its run (its top-level `environment` mapping): the
    # runner applies only names starting with one of these, before the model is imported. A component whose settings
    # are read from the environment (v2ecoli's DnaA switches) names them here; nothing else is ever set from a document
    run_environment: list[str] = Field(default_factory=list)
    # variables the entry's image sets for every run, whatever the document says (a document cannot set them: they are
    # not under a `run_environment` prefix). v2ecoli's V2ECOLI_UNTRUSTED_DOCUMENTS makes its batch step load nothing a
    # document names. Values are plain words, so the definition can quote them without expansion
    image_environment: dict[str, str] = Field(default_factory=dict)

    @field_validator("image_environment")
    @classmethod
    def _image_environment_is_plain(cls, value: dict[str, str]) -> dict[str, str]:
        for name, text in value.items():
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or not re.fullmatch(r"[A-Za-z0-9_./:-]*", text):
                raise ValueError(f"image_environment {name}={text!r}: an upper-case name and a plain value")
            if name in IMAGE_SETS:
                raise ValueError(f"image_environment {name}: the image sets it itself")
        return value

    # Plain words too, since the image quotes them: an Apptainer definition would expand `$` or a backtick when a run
    # starts, a Dockerfile when the image is built (environments/pixi.py)
    @field_validator("types")
    @classmethod
    def _types_are_module_attributes(cls, value: list[str]) -> list[str]:
        for name in value:
            if not re.fullmatch(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*(:[A-Za-z_]\w*)?", name, flags=re.ASCII):
                raise ValueError(f"types {name!r}: `module.path:attribute`")
        return value

    @field_validator("run_environment")
    @classmethod
    def _run_environment_is_prefixes(cls, value: list[str]) -> list[str]:
        for prefix in value:
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", prefix):
                raise ValueError(f"run_environment {prefix!r}: an upper-case prefix")
        return value

    # the library entries a component needs installed beside it (an engine its package does not declare), which join
    # the entries a document is inferred to need (docs/plan-environment-composition.md, D7.2)
    requires: list[str] = Field(default_factory=list)
    # a core entry's classes the engine also registers under their bare class name (process-bigraph's
    # `local:RAMEmitter`): an address naming one is checked as `<its module root>.<Name>`, and the document is left as
    # written, since the engine resolves both forms to the same class
    short_names: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    reviewer: str | None = None
    # the entry whose classes are the standard ones for what this entry's also provide (the same simulator, often the
    # same class names): this one is an alternative, offered and trusted on its own level but not what the service's
    # own runs use. viva-copasi and viva-tellurium are alternatives to pbsim-common until the two are reconciled.
    alternative_to: str | None = None
    # the Auth0 role a caller must hold to see or use this entry, for a private repository (registry/access.py;
    # docs/plan-private-repo-usage.md): everything made of it (an environment, its versions, its runs) is hidden from
    # every other caller
    access_role: str | None = None
    # generic-check failures accepted for this entry's components, each with its reason and evidence
    accepted_findings: list[AcceptedFinding] = Field(default_factory=list)
    # whose commit an environment administrator may move by making a version, without a pull request
    # (docs/plan-entry-updates.md, E2): any commit on the repository's default branch (`main`), or only one a release
    # tag points at (`tags`). Only a git install can move; its compliance cases are what certify the new commit.
    # `branches`: a commit on a named branch of the repository itself (its head, or behind it: a fork's is refused), for
    # a version only its maker and the other environment administrators run until an administrator makes it the
    # default (docs/plan-entry-updates.md, "A commit on any branch")
    updates: Literal["main", "tags", "branches"] | None = None

    @model_validator(mode="after")
    def _pinned(self) -> "RegistryEntry":
        if self.version is None and self.commit is None:
            raise ValueError(f"registry entry {self.id!r} must be pinned by version or commit")
        if self.access_role is not None and self.access_role.strip() in ("", DEFAULT_ROLE):
            raise ValueError(f"registry entry {self.id!r}: `access_role` names a role only some callers hold")
        if self.kind in ("component", "core") and not self.module_roots:
            raise ValueError(f"registry entry {self.id!r} is a {self.kind}, so it needs `module_roots`")
        if self.kind == "core" and (self.install is not None or self.conda):
            raise ValueError(f"registry entry {self.id!r} is core: the composition installs it, so it has no install")
        if self.accepted_findings and (self.install is None or self.install.git is None):
            raise ValueError(f"registry entry {self.id!r} accepts findings: its evidence is checked at a git commit")
        for accepted in self.accepted_findings:
            if not any(accepted.component == r or accepted.component.startswith(f"{r}.") for r in self.module_roots):
                raise ValueError(f"registry entry {self.id!r} accepts a finding for {accepted.component}, not its own")
        if self.short_names and (self.kind != "core" or len(self.module_roots) != 1):
            raise ValueError(f"registry entry {self.id!r}: only a core entry with one module root has `short_names`")
        if self.updates is not None and (self.install is None or self.install.git is None):
            raise ValueError(f"registry entry {self.id!r} has `updates`, which only a `git` install can follow")
        return self

    def at_commit(self, commit: str) -> "RegistryEntry":
        """This entry moved to ``commit`` (docs/plan-entry-updates.md): its pin and its install's, nothing else."""
        if self.install is None or self.install.git is None:
            raise ValueError(f"registry entry {self.id!r} is not a git install, so it has no commit to move")
        return self.model_copy(update={"commit": commit, "install": self.install.model_copy(update={"commit": commit})})


class Manifest(BaseModel):
    entries: list[RegistryEntry]

    @model_validator(mode="after")
    def _unique_ids(self) -> "Manifest":
        ids = [entry.id for entry in self.entries]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate registry entry ids: {duplicates}")
        unknown = sorted({r for e in self.entries for r in e.requires if r not in ids})
        if unknown:
            raise ValueError(f"`requires` names entries the manifest does not have: {unknown}")
        by_id = {entry.id: entry for entry in self.entries}
        for entry in self.entries:
            if entry.alternative_to is None:
                continue
            standard = by_id.get(entry.alternative_to)
            if standard is None or standard.id == entry.id:
                raise ValueError(f"{entry.id!r} is an alternative to {entry.alternative_to!r}, not another entry")
            if entry.kind != "component" or standard.kind != "component":
                raise ValueError(f"{entry.id!r}: an alternative and its standard entry are both components")
            if standard.alternative_to is not None:
                raise ValueError(
                    f"{entry.id!r} is an alternative to {standard.id!r}, itself an alternative: name the standard one"
                )
        return self

    def with_requirements(self, entry_ids: set[str]) -> set[str]:
        """The entries, and every entry they require, transitively."""
        by_id = {entry.id: entry for entry in self.entries}
        found, pending = set(), list(entry_ids)
        while pending:
            entry_id = pending.pop()
            if entry_id in found:
                continue
            found.add(entry_id)
            entry = by_id.get(entry_id)
            pending.extend(entry.requires if entry is not None else [])
        return found

    def core_entries(self) -> list[RegistryEntry]:
        """The entries every composed environment provides through its core."""
        return [entry for entry in self.entries if entry.kind == "core"]

    def qualified(self, target: str) -> str:
        """A bare class name a core entry lists in `short_names` as `<module root>.<Name>`; others as they are."""
        if "." not in target:
            for entry in self.core_entries():
                if target in entry.short_names:
                    return f"{entry.module_roots[0]}.{target}"
        return target

    @model_validator(mode="after")
    def _accepted_findings_are_their_own(self) -> "Manifest":
        """An entry accepts findings only for its own classes: a nested root's class is its entry's."""
        for entry in self.entries:
            for accepted in entry.accepted_findings:
                if self.entry_for_module(accepted.component) is not entry:
                    raise ValueError(
                        f"{entry.id!r} accepts a finding for {accepted.component}, which another entry's root holds"
                    )
        return self

    def entry_for_module(self, module: str) -> RegistryEntry | None:
        """The entry whose longest module root contains `module`, so a nested root wins over its parent."""
        best: tuple[int, RegistryEntry] | None = None
        for entry in self.entries:
            for root in entry.module_roots:
                if (module == root or module.startswith(root + ".")) and (best is None or len(root) > best[0]):
                    best = (len(root), entry)
        return None if best is None else best[1]


@functools.lru_cache(maxsize=8)
def _parsed(path: Path, stamp: tuple[int, int]) -> object:
    """A YAML file's data, parsed once for each version of the file (``stamp``: its mtime and size). Parsing the two
    registry files takes tens of milliseconds and a request reads the manifest several times (registry/access.py);
    validating them takes about one, so every caller still validates its own copy."""
    return yaml.safe_load(path.read_text())


def _read(path: Path) -> object:
    stat = path.stat()
    return _parsed(path, (stat.st_mtime_ns, stat.st_size))


def load_manifest(path: Path | None = None, catalog_path: Path | None = CATALOG_PATH) -> Manifest:
    """The curated manifest (``path``, manifest.yaml when None, read at call time), plus every catalog entry it does
    not already name. A file is parsed again only when it changes."""
    curated = Manifest.model_validate(_read(path or _MANIFEST_PATH))
    if catalog_path is None or not catalog_path.exists():
        return curated
    named = {entry.id for entry in curated.entries}
    catalog = Manifest.model_validate(_read(catalog_path) or {"entries": []})
    return Manifest(entries=[*curated.entries, *(e for e in catalog.entries if e.id not in named)])
