"""A builder version's OCI recipe (docs/plan-builder-versions.md, B3, B4): the image a composed definition makes, built
by docker on a GitHub runner instead of by Apptainer in the cluster. Each test holds one section of the recipe to the
same section of the definition made from the same record, so a change to one that the other does not make fails here.
(Built for real on 2026-12-04: viva-maboss's version 2 from its recorded workspace and lock, converted to a SIF
unprivileged, passed its compliance case; v2ecoli's variables came out of the conversion as the definition sets
them.)"""

import json
import shlex

import pytest

from compose_api.environments import pixi
from compose_api.environments.pixi import ComposedSpec, PixiLock, pixi_toml
from compose_api.environments.source_credentials import PrivateSource
from compose_api.registry.manifest import IMAGE_SETS, Install, RegistryEntry
from compose_api.simulation.build_k8s import BUILD_GIT_MOUNT, gitconfig_for
from tests.environments.test_pixi import COMPOSITION, _registry_env
from tests.environments.test_url_installs import SHA, WHEEL, _smoldyn

TYPES = ["pbsim_common:standard_types", "v2ecoli.types:ECOLI_BATCH_TYPES"]
OTHER_WHEEL = "https://example.org/wheels/other-1.0-py3-none-any.whl"
OTHER_SHA = "b" * 64


def _with(*entries: RegistryEntry) -> ComposedSpec:
    spec = _registry_env()
    return ComposedSpec(**{**spec.__dict__, "entries": (*spec.entries, *entries)})


def _other() -> RegistryEntry:
    return _smoldyn().model_copy(update={"id": "other", "install": Install(url=OTHER_WHEEL, sha256=OTHER_SHA)})


# name: (workspace, types, run-setting prefixes, image variables, the URL wheels the build's lock names)
RECORDS = {
    "registry_env": (pixi_toml(_registry_env()), _registry_env().types, [], {}, []),
    "settings": (
        pixi_toml(_registry_env()), TYPES, ["V2ECOLI_DNAA_", "DNAA_"], {"V2ECOLI_UNTRUSTED_DOCUMENTS": "1"}, []
    ),
    "no types": (pixi_toml(_registry_env()), [], [], {}, []),
    "url wheel": (pixi_toml(_with(_smoldyn())), _registry_env().types, [], {}, [(WHEEL, SHA)]),
}  # fmt: skip


def _both(name: str) -> tuple[str, str]:
    """The definition and the recipe made from one record, the definition with the lock the recipe's build makes."""
    toml, types, run_environment, image_environment, wheels = RECORDS[name]
    lock = PixiLock("version: 7\npackages:\n" + "".join(f"- pypi: direct+{u}#sha256={s}\n" for u, s in wheels))
    definition = pixi.definition_of(
        toml, types, lock, COMPOSITION.pixi_image, "runner\n", run_environment, image_environment
    ).representation
    recipe = pixi.oci_recipe_of(toml, types, COMPOSITION.pixi_image, run_environment, image_environment)
    return definition, recipe


def _section(definition: str, name: str) -> str:
    return definition.split(f"\n%{name}\n", 1)[1].split("\n%", 1)[0]


def _heredoc(recipe: str) -> str:
    return recipe.split("RUN <<'COMPOSE_API_POST'\n", 1)[1].split("COMPOSE_API_POST\n", 1)[0]


def _instructions(recipe: str) -> list[tuple[str, str]]:
    """The recipe's instructions, (keyword, the rest), its RUN's script and the line that ends it left out."""
    outside = recipe.replace(_heredoc(recipe) + "COMPOSE_API_POST\n", "", 1)
    return [(line.split(" ", 1)[0], line.split(" ", 1)[1]) for line in outside.splitlines() if line]


def _of(recipe: str, keyword: str) -> list[str]:
    return [rest for kind, rest in _instructions(recipe) if kind == keyword]


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_is_exactly_a_base_two_copies_one_install_its_variables_and_an_entrypoint(record: str) -> None:
    definition, recipe = _both(record)
    kinds = [kind for kind, _ in _instructions(recipe)]
    assert kinds == ["FROM", "RUN", "COPY", "COPY", "RUN", *["ENV"] * kinds.count("ENV"), "ENTRYPOINT"]
    sections = [line[1:] for line in definition.splitlines() if line.startswith("%")]
    assert sections == ["labels", "files", "post", "environment", "runscript"]  # what each test below compares


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_starts_from_the_definitions_pixi_image(record: str) -> None:
    definition, recipe = _both(record)
    assert definition.splitlines()[1] == f"From: {COMPOSITION.pixi_image}"
    assert _of(recipe, "FROM") == [COMPOSITION.pixi_image]


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_copies_the_definitions_files_to_the_same_places_readable_by_all(record: str) -> None:
    """Readable by all whatever their modes in the build context, as the cluster's build unpacks them, so the service
    user who runs the image can read the runner; in directories made first, as %files makes them, since a directory
    `COPY --chmod=0644` made would be one only root could enter (the first build of this recipe lost its environment
    so)."""
    definition, recipe = _both(record)
    placed = {
        source.rpartition("/")[2]: target
        for source, target in (line.split() for line in _section(definition, "files").strip().splitlines())
    }
    copied: dict[str, str] = {}
    for line in _of(recipe, "COPY"):
        mode, *sources, target = line.split()
        assert mode == "--chmod=0644"
        copied |= {s: target + s if target.endswith("/") else target for s in sources}
    assert copied == placed
    made = _of(recipe, "RUN")[0]
    assert made.split()[:2] == ["mkdir", "-p"] and set(made.split()[2:]) == {
        t.rpartition("/")[0] for t in placed.values()
    }
    assert set(copied) | {pixi.OCI_RECIPE} == set(pixi.OCI_CONTEXT)  # the build context is these files, nothing else


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_installs_the_lock_with_the_definitions_post_run_as_apptainer_runs_it(record: str) -> None:
    """Apptainer runs %post with `/bin/sh -ex` (internal/pkg/build/util.go, getSectionScriptArgs, v1.3.6)."""
    definition, recipe = _both(record)
    assert _heredoc(recipe) == "set -ex\n" + _section(definition, "post").removeprefix("\n")


@pytest.mark.parametrize("record", RECORDS)
def test_the_install_indexes_the_process_modules_into_the_image(record: str) -> None:
    """The install primes bigraph-schema's module index with the runner, under the variables a run has, into a path
    runs are told to read; a failure fails the build."""
    definition, recipe = _both(record)
    post = _section(definition, "post")
    lines = post.splitlines()
    priming = next(i for i, line in enumerate(lines) if "prime-discovery" in line)
    assert f"BIGRAPH_SCHEMA_CACHE_DIR={pixi.DISCOVERY_CACHE_DIR}" in lines[priming]
    assert pixi.RUNNER in lines[priming] and "||" not in lines[priming]
    before = "\n".join(lines[:priming])
    assert "export LD_LIBRARY_PATH=" in before
    for name in RECORDS[record][3]:
        assert f"export {name}=" in before
    assert f"BIGRAPH_SCHEMA_CACHE_DIR={pixi.DISCOVERY_CACHE_DIR}" in _section(definition, "environment")
    assert f"ENV BIGRAPH_SCHEMA_CACHE_DIR={pixi.DISCOVERY_CACHE_DIR}" in recipe


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_sets_the_definitions_variables_and_expands_only_the_library_path(record: str) -> None:
    """Docker expands `$` when it builds the image, Apptainer when a run starts: only LD_LIBRARY_PATH's own value,
    which neither sets before (the base image has none), may hold one."""
    definition, recipe = _both(record)

    def pair(word: str) -> tuple[str, str]:
        name, _, value = word.partition("=")
        return name, value

    exported: list[tuple[str, str]] = []
    for line in _section(definition, "environment").splitlines():
        words = shlex.split(line, comments=True)
        if words:
            assert words[0] == "export", line
            exported += [pair(word) for word in words[1:]]
    set_ = [pair(shlex.split(line)[0]) for line in _of(recipe, "ENV")]
    assert dict(set_) == dict(exported)
    assert len(dict(set_)) == len(set_) and len(dict(exported)) == len(exported)  # no name set twice
    assert {name for name, value in set_ + exported if "$" in value or "`" in value} == {"LD_LIBRARY_PATH"}
    assert "COMPOSE_RUNNER_TYPES" in dict(set_)


@pytest.mark.parametrize("record", RECORDS)
def test_the_recipe_runs_documents_with_the_definitions_runscript(record: str) -> None:
    definition, recipe = _both(record)
    words = shlex.split(_section(definition, "runscript"), comments=True)
    assert words[0] == "exec" and words[-1] == "$@"  # the runscript passes its arguments on
    (entrypoint,) = _of(recipe, "ENTRYPOINT")
    assert json.loads(entrypoint) == words[1:-1]  # Apptainer appends a run's arguments to ENTRYPOINT


def test_the_workspace_names_the_wheels_its_lock_will_check() -> None:
    """The recipe is made before the lock, so it takes the URL wheels from the workspace: the same as the lock's."""
    toml = pixi_toml(_with(_smoldyn(), _other()))
    lock = PixiLock(
        "version: 7\npackages:\n"
        f"- pypi: direct+{OTHER_WHEEL}#sha256={OTHER_SHA}\n  name: other\n"
        f"- pypi: direct+{WHEEL}#sha256={SHA}\n  name: smoldyn\n"
    )  # a lock's order is its own
    assert (
        sorted(pixi.workspace_url_wheels(toml))
        == sorted(pixi.url_wheels(lock))
        == sorted([(WHEEL, SHA), (OTHER_WHEEL, OTHER_SHA)])
    )
    recipe = pixi.oci_recipe_of(toml, [], COMPOSITION.pixi_image)
    for url in (WHEEL, OTHER_WHEEL):
        assert recipe.index(f"curl -fsSL '{url}'") < recipe.index("pixi install --frozen")
    assert pixi.workspace_url_wheels(pixi_toml(_registry_env())) == []
    assert "curl" not in pixi.oci_recipe_of(pixi_toml(_registry_env()), [], COMPOSITION.pixi_image)


def test_an_entry_cannot_set_what_the_image_sets_itself() -> None:
    """The image's own variables are set after an entry's in the definition and before it in no order a Dockerfile
    keeps, so an entry setting one would make the two images differ (an entry's LD_LIBRARY_PATH reached the
    definition's runs and not the recipe's); PATH, Apptainer converts apart."""
    exported = {
        word.split("=", 1)[0]
        for line in _section(_both("settings")[0], "environment").splitlines()
        for word in shlex.split(line, comments=True)[1:]
    }
    image_own = exported - {"V2ECOLI_UNTRUSTED_DOCUMENTS"}  # the record's one entry variable; the rest are the image's
    assert image_own | {"PATH"} == IMAGE_SETS
    base = {"package": "m", "source": "https://e.org", "version": "1", "module_roots": ["m"], "level": "tested",
            "install": {"pypi": "m", "version": "1"}}  # fmt: skip
    for name in sorted(IMAGE_SETS):
        with pytest.raises(ValueError, match="the image sets it itself"):
            RegistryEntry.model_validate({"id": "m", **base, "image_environment": {name: "/opt/vendor/lib"}})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("types", ["pbsim_common:$HOME"]),
        ("types", ["mod`id`:x"]),
        ("types", ["a b:c"]),
        ("types", ["mod:attr:more"]),
        ("run_environment", ["MODEL_$X"]),
        ("run_environment", ["lower_"]),
        ("run_environment", [""]),
    ],
)
def test_type_tables_and_run_setting_prefixes_are_plain_words(field: str, value: list[str]) -> None:
    base = {"id": "m", "package": "m", "source": "https://e.org", "version": "1", "module_roots": ["m"],
            "level": "tested", "install": {"pypi": "m", "version": "1"}}  # fmt: skip
    with pytest.raises(ValueError, match=field):
        RegistryEntry.model_validate({**base, field: value})
    good = {
        "types": ["pbsim_common:standard_types", "a.b", "v2ecoli.types:ECOLI_BATCH_TYPES"],
        "run_environment": ["DNAA_"],
    }
    RegistryEntry.model_validate({**base, field: good[field]})


def test_the_manifest_and_the_catalog_load_under_these_rules() -> None:
    """Both are validated entry by entry when they load: every entry today has plain types and prefixes."""
    from compose_api.registry.catalog import read_catalog
    from compose_api.registry.manifest import load_manifest

    entries = [*load_manifest().entries, *read_catalog().values()]
    assert (
        any(e.types for e in entries)
        and any(e.run_environment for e in entries)
        and any(e.image_environment for e in entries)
    )


def test_a_private_versions_recipe_installs_from_its_sources_clones_and_keeps_them_in_no_layer() -> None:
    """Falsified if a version with private sources is installed with anything but its public recipe, plus its
    sources' clones and their gitconfig bound into the install alone (read-only binds, which no layer keeps), and git
    told to read that gitconfig there; or if they are bound anywhere the gitconfig does not fetch them from."""
    toml = pixi_toml(_registry_env())
    public = pixi.oci_recipe_of(toml, [], COMPOSITION.pixi_image)
    private = pixi.oci_recipe_of(toml, [], COMPOSITION.pixi_image, sources_mount=BUILD_GIT_MOUNT)
    mounts = (
        f"--mount=type=bind,source={pixi.OCI_SOURCES},target={BUILD_GIT_MOUNT} "
        f"--mount=type=bind,source={pixi.OCI_GITCONFIG},target={pixi.OCI_GITCONFIG_PATH} "
    )
    assert private == public.replace(
        "RUN <<'COMPOSE_API_POST'\nset -ex\n",
        f"RUN {mounts}<<'COMPOSE_API_POST'\nset -ex\nexport GIT_CONFIG_GLOBAL={pixi.OCI_GITCONFIG_PATH}\n",
    )
    assert private != public
    assert f'[url "file://{BUILD_GIT_MOUNT}/0"]' in gitconfig_for([PrivateSource("https://github.com/o/r", "c")], [])
