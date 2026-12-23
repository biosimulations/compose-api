"""Composed environments as pixi (docs/plan-environment-composition.md, C2, step 3).

A composed environment is a set of registry entries. Its spec (:class:`ComposedSpec`) is what they say about
installing themselves, plus the common core and the date nothing newer may be resolved than; :func:`pixi_toml` turns it
into a pixi workspace, which an unprivileged Job locks (``build_k8s.lock_job``); and :func:`composed_definition` is the
Apptainer definition that installs exactly that lock, frozen, and runs documents with compose-api's runner (runtime
contract 2). The lock is in the definition, so the definition's hash, the simulator's identity, changes exactly when
the lock does, as for a shared version (``definition.py``).
"""

import datetime
import hashlib
import json
import posixpath
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from compose_api.registry.environments import Composition, EnvironmentSpec
from compose_api.registry.manifest import Manifest, RegistryEntry
from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr

RUNTIME_CONTRACT = 2  # compose-api's runner (environments/runner.py) answers the job; a change to it is a new contract
WORKSPACE = "/opt/environment"
RUNNER = "/opt/compose-api/runner.py"
SHELL_HOOK = f"{WORKSPACE}/shell-hook.sh"
# Where a composed image keeps bigraph-schema's index of its process modules (BIGRAPH_SCHEMA_CACHE_DIR): written by
# the build (`runner.prime_discovery`) and read by runs, outside the $HOME that `--compat` empties for each run
DISCOVERY_CACHE_DIR = f"{WORKSPACE}/.bigraph-schema-discovery"
# How to enter a composed image's Python: pixi's activation (conda activation scripts, for dolfinx or PETSc) first
PYTHON = ("/bin/bash", "-c", f'source {SHELL_HOOK} && exec python "$@"', "python")
DEFAULT_PYTHON_VERSION = "3.12"
# Development tooling that workspaces send to a branch of its own repository (`[tool.uv.sources]`). pixi follows those
# sources for a package it installs from git, so the only candidate is the branch's tip, whose requirements can exceed
# the core's pins (viva-superpowers 0.24.0 needed bigraph-schema>=1.8.2 while the core had 1.8.1) and make the lock
# unsatisfiable. The lock takes these from the package index instead, unless an entry installs one itself (pixi 0.68.1
# has no switch to ignore sources).
INDEX_ONLY = ("pbg-superpowers", "viva-superpowers", "vivarium-workbench")


def _toml(value: object) -> str:
    """A TOML value from strings, lists of strings and inline tables (JSON's string escapes are TOML's)."""
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value)


def _pinned(entry: RegistryEntry, pins: dict[str, str]) -> RegistryEntry:
    """The entry as its environment installs it: at the environment's pinned commit, when it pins one (the entry in the
    manifest is unchanged; registry_env's pins are a declaration, not an edit of the entry)."""
    commit = pins.get(entry.id)
    if commit is None or entry.install is None or entry.install.commit == commit:
        return entry
    return entry.model_copy(update={"install": entry.install.model_copy(update={"commit": commit})})


@dataclass(frozen=True)
class ComposedSpec:
    """What a composed version is made from: its entries' installs, the core, Python, and the resolution date."""

    environment: str
    entries: tuple[RegistryEntry, ...]
    core: tuple[tuple[str, str], ...]
    platform: str
    python_version: str
    resolved_at: datetime.datetime

    @classmethod
    def of(
        cls,
        spec: EnvironmentSpec,
        manifest: Manifest,
        composition: Composition,
        resolved_at: datetime.datetime,
        entries: list[str] | None = None,
    ) -> "ComposedSpec":
        """The environment's own entries (``entries`` names another set, for a mash-up), resolved at ``resolved_at``.
        `KeyError` for an entry the manifest does not have."""
        by_id = {e.id: e for e in manifest.entries}
        chosen = entries if entries is not None else spec.entries
        pins = spec.pins if entries is None else {}  # a mash-up's entries are not the environment's to pin
        utc = resolved_at.astimezone(datetime.UTC) if resolved_at.tzinfo else resolved_at.replace(tzinfo=datetime.UTC)
        return cls(
            environment=spec.name,
            entries=tuple(_pinned(by_id[entry_id], pins) for entry_id in chosen),
            core=tuple(sorted(composition.core.items())),
            platform=composition.platform,
            python_version=spec.python_version or DEFAULT_PYTHON_VERSION,
            resolved_at=utc.replace(microsecond=0),
        )

    @property
    def types(self) -> list[str]:
        """The type tables the runner registers, from every entry, in order."""
        return [t for entry in self.entries for t in entry.types]

    @property
    def run_environment(self) -> list[str]:
        """The environment-variable prefixes a document may set, from every entry, in order, once each."""
        return list(dict.fromkeys(p for entry in self.entries for p in entry.run_environment))

    @property
    def image_environment(self) -> dict[str, str]:
        """The variables the image sets for every run, from every entry."""
        return {name: text for entry in self.entries for name, text in entry.image_environment.items()}

    def as_json(self) -> dict[str, Any]:
        """The spec as a version records it. A private repository's entry also records its role, so the Jobs that
        fetch it, later as well, know to (``source_credentials.private_sources``)."""
        return {
            "entries": [
                {
                    "id": e.id,
                    "install": e.install.model_dump(exclude_defaults=True) if e.install else None,
                    "conda": e.conda,
                    **({"access_role": e.access_role} if e.access_role else {}),
                    # its accepted findings: their evidence is checked at the entry's commit before the version is
                    # locked (build_k8s.evidence_script), and only these are accepted in it (contents._store)
                    **({"accepted": [a.model_dump() for a in e.accepted_findings]} if e.accepted_findings else {}),
                }
                for e in self.entries
            ],
            "core": dict(self.core),
            "platform": self.platform,
            "python": self.python_version,
            "types": self.types,
            # only when an entry declares some, so every other version's record is as it was
            **({"run_environment": self.run_environment} if self.run_environment else {}),
            **({"image_environment": self.image_environment} if self.image_environment else {}),
        }


def pixi_toml(spec: ComposedSpec) -> str:
    """The pixi workspace for ``spec``: conda-forge for Python and what entries need from it, PyPI and git for the rest,
    every PyPI release exact and every git source at its commit, nothing newer than ``resolved_at``. ``INDEX_ONLY``
    tools come from the index whatever a git package's own sources say."""
    conda: dict[str, str] = {"python": f"{spec.python_version}.*"}
    pypi: dict[str, Any] = {name: f"=={version}" for name, version in spec.core}
    for entry in spec.entries:
        conda.update(entry.conda)
        install = entry.install
        if install is None:
            continue
        if install.git is not None:
            source: dict[str, Any] = {"git": install.git, "rev": install.commit}
        elif install.url is not None:
            # the hash rides in the URL, so the lock (and the version's identity) carries it; the build checks it
            source = {"url": f"{install.url}#sha256={install.sha256}"}
        else:
            source = {"version": f"=={install.version}"}
        if install.extras:
            source["extras"] = install.extras
        pypi[install.name] = source if len(source) > 1 or install.git or install.url else source["version"]
    lines = [
        "[workspace]",
        f"name = {_toml(spec.environment)}",
        'channels = ["conda-forge"]',
        f"platforms = {_toml([spec.platform])}",
        f"exclude-newer = {_toml(spec.resolved_at.strftime('%Y-%m-%dT%H:%M:%SZ'))}",
        "",
        "[dependencies]",
        *(f"{_toml(name)} = {_toml(value)}" for name, value in conda.items()),
        "",
        "[pypi-dependencies]",
        *(f"{_toml(name)} = {_toml(value)}" for name, value in pypi.items()),
        "",
    ]
    index_only = [name for name in INDEX_ONLY if name not in pypi]
    if index_only:
        lines += [
            "[pypi-options.dependency-overrides]",
            *(f"{_toml(name)} = {_toml('>=0')}" for name in index_only),
            "",
        ]
    return "\n".join(lines)


@dataclass(frozen=True)
class PixiLock:
    """A composed version's lock: ``pixi.lock`` as the lock Job wrote it. Its hash is the version's lock identity."""

    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


# Where the build puts the files a composed definition copies in (``build_k8s.build_job``'s ``files``): they are not in
# the definition itself, which Apptainer reads one section at a time and refuses past 64 KiB a section (a pixi.lock
# is larger). The definition records each file's sha256 instead, so its hash still changes exactly when they do.
BUILD_FILES = "/work/files"
TOML_FILE, LOCK_FILE, RUNNER_FILE = "pixi.toml", "pixi.lock", "runner.py"

# What installs the lock in the image: the Apptainer definition's %post, and the OCI recipe's RUN (`_OCI_TEMPLATE`)
_POST = """\
# pixi installs a git source with the git executable, which the pixi image lacks, and Git LFS replaces a source's
# LFS pointers with their files as it checks the source out (a private source's from the clone's store, `lfs.storage`)
apt-get update
apt-get install -y --no-install-recommends git git-lfs ca-certificates
git lfs install --system
rm -rf /var/lib/apt/lists/*
{url_checks}cd {workspace}
# exactly the lock: --frozen never re-solves
pixi install --frozen
pixi shell-hook --frozen > {shell_hook}
# index the installed process modules into the image, with the variables a run has: a module that failed to import
# here would be missing from the index
{priming_variables}export LD_LIBRARY_PATH={workspace}/.pixi/envs/default/lib${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}
BIGRAPH_SCHEMA_CACHE_DIR={cache_dir} bash -c 'source {shell_hook} && exec python {runner} prime-discovery'
rm -rf /root/.cache/rattler /root/.cache/uv
"""

_TEMPLATE = (
    """\
Bootstrap: docker
From: {pixi_image}

%labels
    org.biosimulations.compose.pixi-toml.sha256 {toml_sha256}
    org.biosimulations.compose.pixi-lock.sha256 {lock_sha256}
    org.biosimulations.compose.runner.sha256 {runner_sha256}

%files
    {files}/{toml_file} {workspace}/pixi.toml
    {files}/{lock_file} {workspace}/pixi.lock
    {files}/{runner_file} {runner}

%post

"""
    + _POST
    + """
%environment
export COMPOSE_RUNNER_TYPES={types}
export BIGRAPH_SCHEMA_CACHE_DIR={cache_dir}
{run_environment}# wheels that link libpython (libroadrunner) find conda-forge's here: the wheel carries no rpath to it
export LD_LIBRARY_PATH={workspace}/.pixi/envs/default/lib${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}
# the image is read-only under --compat: caches and temporary files go to /tmp
export TMPDIR=/tmp MPLCONFIGDIR=/tmp XDG_CACHE_HOME=/tmp

%runscript
# run by /bin/sh, which has no `source`: pixi's activation is a bash script
exec /bin/bash -c 'source {shell_hook} && exec python {runner} "$@"' runner "$@"
"""
)


# A wheel installed by URL (composition 7c-2): pixi checks no hash for a direct URL, neither when it locks nor when it
# installs, so the build fetches each one first and checks it against the sha256 its entry gave (carried in the lock as
# the URL's fragment). Only a lock with such a wheel gets these lines, so every other definition is unchanged.
_URL_WHEEL = re.compile(r"^- pypi: direct\+(https://[^\s#]+\.whl)#sha256=([0-9a-f]{64})$", re.MULTILINE)
_URL_CHECKS = """\
# wheels by URL: pixi checks no hash of its own, so each is checked against its entry's sha256 before installing
apt-get update
apt-get install -y --no-install-recommends curl
rm -rf /var/lib/apt/lists/*
{checks}"""
_URL_CHECK = """\
curl -fsSL '{url}' -o /tmp/url.whl || exit 1
echo '{sha256}  /tmp/url.whl' | sha256sum -c - || {{ echo 'sha256 mismatch: {url}' >&2; exit 1; }}
rm -f /tmp/url.whl
"""


def url_wheels(lock: PixiLock) -> list[tuple[str, str]]:
    """Every wheel the lock installs by URL, with the sha256 its entry gave: (url, sha256), in lock order."""
    return [(m.group(1), m.group(2)) for m in _URL_WHEEL.finditer(lock.text)]


def workspace_url_wheels(toml: str) -> list[tuple[str, str]]:
    """Every wheel the workspace installs by URL, with the sha256 its entry gave (``pixi_toml`` writes it as the URL's
    fragment, which the lock keeps), in the workspace's order: the wheels :func:`url_wheels` finds in its lock, known
    before it is made. Unlike the lock's, these leave out a package's own dependency by URL with a hash, which only the
    lock would show: the cluster's definition, made from the lock, would check that one against its package's claimed
    hash, and this recipe does not."""
    wheels = []
    for value in tomllib.loads(toml).get("pypi-dependencies", {}).values():
        if isinstance(value, dict) and "url" in value:
            url, _, sha256 = str(value["url"]).partition("#sha256=")
            wheels.append((url, sha256))
    return wheels


def _url_checks(wheels: list[tuple[str, str]]) -> str:
    if not wheels:
        return ""
    return _URL_CHECKS.format(checks="".join(_URL_CHECK.format(url=url, sha256=sha) for url, sha in wheels))


def _terminated(text: str) -> str:
    return text if text.endswith("\n") else text + "\n"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def runner_source() -> str:
    """compose-api's runner as it is now: a composed version records it when it is created, and builds with that."""
    from compose_api.environments import runner

    return _terminated(Path(runner.__file__).read_text())


def composed_files(toml: str, lock: PixiLock, runner: str) -> dict[str, str]:
    """The files a composed definition copies in, by name under ``BUILD_FILES``."""
    return {TOML_FILE: _terminated(toml), LOCK_FILE: _terminated(lock.text), RUNNER_FILE: _terminated(runner)}


def composed_definition(spec: ComposedSpec, lock: PixiLock, pixi_image: str) -> ContainerizationFileRepr:
    """The definition of a composed version made from ``spec`` and locked as ``lock``, built from ``pixi_image``."""
    return definition_of(
        pixi_toml(spec), spec.types, lock, pixi_image, runner_source(), spec.run_environment, spec.image_environment
    )


def definition_of(
    toml: str,
    types: list[str],
    lock: PixiLock,
    pixi_image: str,
    runner: str,
    run_environment: list[str] | None = None,
    image_environment: dict[str, str] | None = None,
) -> ContainerizationFileRepr:
    """The definition from what a composed version records: its workspace, its runner types, its lock, its image, and
    the runner it was made with (its files are built beside it: ``composed_files``)."""
    files = composed_files(toml, lock, runner)
    prefix_line = (
        f"export COMPOSE_RUNNER_ENV_PREFIXES={json.dumps(','.join(run_environment))}\n" if run_environment else ""
    )
    variable_lines = _exports(image_environment)
    representation = _TEMPLATE.format(
        pixi_image=pixi_image,
        toml_sha256=_sha256(files[TOML_FILE]),
        lock_sha256=_sha256(files[LOCK_FILE]),
        runner_sha256=_sha256(files[RUNNER_FILE]),
        files=BUILD_FILES,
        toml_file=TOML_FILE,
        lock_file=LOCK_FILE,
        runner_file=RUNNER_FILE,
        workspace=WORKSPACE,
        shell_hook=SHELL_HOOK,
        runner=RUNNER,
        types=json.dumps(",".join(types)),
        # lines only for an environment that declares prefixes or variables, so every other definition is byte for
        # byte as it was
        run_environment=prefix_line + variable_lines,
        url_checks=_url_checks(url_wheels(lock)),
        cache_dir=DISCOVERY_CACHE_DIR,
        priming_variables=variable_lines,
    )
    return ContainerizationFileRepr(
        representation=representation, containerization_engine=ContainerizationEngine.APPTAINER
    )


# A builder version's image (docs/plan-builder-versions.md, B3, B4): what a composed definition makes, built as an OCI
# image by docker on a GitHub runner, from the lock the build job made there beside this recipe and the files it copies
# (its build context: OCI_CONTEXT).
# - %post runs as one script, as Apptainer runs it (`/bin/sh -ex`).
# - The files are copied in readable by all, as the cluster's build unpacks them (``build_k8s.encode_files``), whatever
#   their modes in the context, into directories made first, as %files makes them: `COPY --chmod` gives a directory it
#   makes the files' mode, which only root can enter (seen 2026-12-04: the image lost its environment).
# - Apptainer makes the SIF's environment from ENV and its runscript from ENTRYPOINT when it pulls the image.
# - The image's digest is its identity, so it carries no labels of its files' hashes: the files are in it.
OCI_RECIPE = "Dockerfile"
OCI_CONTEXT = (TOML_FILE, LOCK_FILE, RUNNER_FILE, OCI_RECIPE)
# A version with private sources (docs/plan-builder-versions.md, "Private sources"): its context also holds
# their clones, fetched by the run's trusted job, and the gitconfig that fetches them from those clones, both bound
# into the install alone (read-only, kept in no layer), where git reads that gitconfig.
OCI_SOURCES = "git"
OCI_GITCONFIG = "gitconfig"
OCI_GITCONFIG_PATH = "/etc/compose-api-gitconfig"
_OCI_TEMPLATE = """\
FROM {pixi_image}
RUN mkdir -p {workspace} {runner_directory}
COPY --chmod=0644 {toml_file} {lock_file} {workspace}/
COPY --chmod=0644 {runner_file} {runner}
RUN {mounts}<<'COMPOSE_API_POST'
set -ex
{post}COMPOSE_API_POST
{environment}ENTRYPOINT {entrypoint}
"""


def _exports(variables: dict[str, str] | None) -> str:
    """Shell lines that export the variables an environment's image sets."""
    return "".join(f"export {n}={json.dumps(v)}\n" for n, v in (variables or {}).items())


def oci_recipe_of(
    toml: str,
    types: list[str],
    pixi_image: str,
    run_environment: list[str] | None = None,
    image_environment: dict[str, str] | None = None,
    sources_mount: str | None = None,
) -> str:
    """The OCI recipe (a Dockerfile) of the image :func:`definition_of` defines from the same record: the same base,
    files, install, variables and runscript. The lock is the build's own, so it is not an argument: its URL wheels are
    the workspace's (:func:`workspace_url_wheels`). With ``sources_mount``, the install fetches the version's private
    sources from their clones, bound there (`OCI_SOURCES`, `OCI_GITCONFIG`)."""
    variables = {
        "COMPOSE_RUNNER_TYPES": json.dumps(",".join(types)),
        **({"COMPOSE_RUNNER_ENV_PREFIXES": json.dumps(",".join(run_environment))} if run_environment else {}),
        **{name: json.dumps(text) for name, text in (image_environment or {}).items()},
        "LD_LIBRARY_PATH": f"{WORKSPACE}/.pixi/envs/default/lib${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}",
        "TMPDIR": "/tmp",  # noqa: S108 - the image's, as the definition's %environment
        "MPLCONFIGDIR": "/tmp",  # noqa: S108
        "XDG_CACHE_HOME": "/tmp",  # noqa: S108
        "BIGRAPH_SCHEMA_CACHE_DIR": DISCOVERY_CACHE_DIR,
    }
    post = _POST.format(
        url_checks=_url_checks(workspace_url_wheels(toml)),
        workspace=WORKSPACE,
        shell_hook=SHELL_HOOK,
        cache_dir=DISCOVERY_CACHE_DIR,
        runner=RUNNER,
        priming_variables=_exports(image_environment),
    )
    mounts = ""
    if sources_mount is not None:
        mounts = (
            f"--mount=type=bind,source={OCI_SOURCES},target={sources_mount} "
            f"--mount=type=bind,source={OCI_GITCONFIG},target={OCI_GITCONFIG_PATH} "
        )
        post = f"export GIT_CONFIG_GLOBAL={OCI_GITCONFIG_PATH}\n{post}"
    return _OCI_TEMPLATE.format(
        mounts=mounts,
        pixi_image=pixi_image,
        toml_file=TOML_FILE,
        lock_file=LOCK_FILE,
        runner_file=RUNNER_FILE,
        workspace=WORKSPACE,
        runner=RUNNER,
        runner_directory=posixpath.dirname(RUNNER),
        post=post,
        environment="".join(f"ENV {name}={value}\n" for name, value in variables.items()),
        entrypoint=json.dumps(["/bin/bash", "-c", f'source {SHELL_HOOK} && exec python {RUNNER} "$@"', "runner"]),
    )
