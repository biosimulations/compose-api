"""An environment may pin an entry to a commit of its own (environments.yaml, `pins`): the composed lock installs that
commit, the manifest entry is unchanged, and a pin that cannot apply is refused when the environment is declared."""

import datetime

import pytest

from compose_api.environments.pixi import ComposedSpec, pixi_toml
from compose_api.registry.environments import Composition, EnvironmentSpec, load_environments, spec_problems
from compose_api.registry.manifest import Install, load_manifest

WHEN = datetime.datetime(2026, 10, 25, 22, tzinfo=datetime.UTC)
COMPOSITION = Composition(pixi_image="ghcr.io/prefix-dev/pixi@sha256:" + "a" * 64, core={"process-bigraph": "1.9.1"})
PIN = "1" * 40


def _registry_env() -> EnvironmentSpec:
    return next(e for e in load_environments().environments if e.name == "registry_env")


def _with_pins(pins: dict[str, str]) -> EnvironmentSpec:
    return _registry_env().model_copy(update={"pins": pins})


def test_a_pin_installs_its_environment_at_the_pinned_commit() -> None:
    manifest = load_manifest()
    own = next(e for e in manifest.entries if e.id == "pbsim-common").install
    assert own is not None and own.commit is not None and own.commit != PIN

    composed = ComposedSpec.of(_with_pins({"pbsim-common": PIN}), manifest, COMPOSITION, WHEN)
    pinned = next(e for e in composed.entries if e.id == "pbsim-common")
    assert pinned.install is not None and pinned.install.commit == PIN
    assert f'"rev" = "{PIN}"' in pixi_toml(composed)
    assert next(e for e in composed.entries if e.id == "pbsim-common").install != own  # the install changed, not a copy


def test_a_pin_does_not_change_the_manifest_or_the_other_entries() -> None:
    manifest = load_manifest()
    before = {e.id: e.install.model_dump() if e.install else None for e in manifest.entries}
    composed = ComposedSpec.of(_with_pins({"pbsim-common": PIN}), manifest, COMPOSITION, WHEN)
    assert {e.id: e.install.model_dump() if e.install else None for e in load_manifest().entries} == before
    for entry in composed.entries:
        if entry.id != "pbsim-common":
            assert entry.install == next(e for e in manifest.entries if e.id == entry.id).install


def test_without_a_pin_the_environment_composes_as_before() -> None:
    manifest = load_manifest()
    composed = ComposedSpec.of(_registry_env(), manifest, COMPOSITION, WHEN)
    assert (
        next(e for e in composed.entries if e.id == "pbsim-common").install
        == next(e for e in manifest.entries if e.id == "pbsim-common").install
    )


def test_a_pin_is_declared_in_environments_yaml_as_a_mapping() -> None:
    spec = EnvironmentSpec.model_validate({**_registry_env().model_dump(), "pins": {"pbsim-common": PIN}})
    assert spec.pins == {"pbsim-common": PIN}
    assert spec_problems(spec, load_manifest(), bundled=False) == []


def test_a_pin_must_name_a_listed_git_entry_at_a_full_commit() -> None:
    manifest = load_manifest()
    problems = spec_problems(_with_pins({"not-listed": PIN, "pbsim-common": "abc123"}), manifest, bundled=False)
    assert any("pins 'not-listed', which it does not list" in p for p in problems)
    assert any("the pin of 'pbsim-common' is not a full 40-character commit" in p for p in problems)


def test_a_pin_on_an_entry_that_is_not_installed_from_git_is_refused() -> None:
    manifest = load_manifest()
    own = next(e for e in manifest.entries if e.id == "pbsim-common")
    from_pypi = own.model_copy(update={"install": Install(pypi="pbsim-common", version="1.0.0")})
    unpinned = manifest.model_copy(
        update={"entries": [from_pypi if e.id == "pbsim-common" else e for e in manifest.entries]}
    )
    problems = spec_problems(_with_pins({"pbsim-common": PIN}), unpinned, bundled=False)
    assert any("pins 'pbsim-common', which does not install from a git commit" in p for p in problems)


def test_the_served_entry_carries_the_commit_its_environment_installs() -> None:
    from compose_api.registry.environments import summarize

    summary = summarize(_with_pins({"pbsim-common": PIN}), {}, None)
    assert summary is not None
    served = {e.id: e.commit for e in summary.entries}
    assert served["pbsim-common"] == PIN
    own = {e.id: e.install.commit if e.install else None for e in load_manifest().entries}
    others = [e for e in summary.entries if e.id != "pbsim-common"]
    assert all(e.commit == own[e.id] for e in others)  # the entries it does not pin keep their own commits


@pytest.mark.parametrize("commit", ["1" * 40 + "\n", "A" * 40, "1" * 39, "g" * 40])
def test_a_commit_must_be_a_full_lowercase_hex_string(commit: str) -> None:
    problems = spec_problems(_with_pins({"pbsim-common": commit}), load_manifest(), bundled=False)
    assert any("not a full 40-character commit" in p for p in problems)


def test_pins_are_for_named_shared_environments_only() -> None:
    mash = _registry_env().model_copy(update={"kind": "mash-up", "pins": {"pbsim-common": PIN}})
    problems = spec_problems(mash, load_manifest(), bundled=False)
    assert any("pins are for named shared environments only" in p for p in problems)


def test_a_mash_up_takes_no_pin() -> None:
    composed = ComposedSpec.of(
        _with_pins({"pbsim-common": PIN}), load_manifest(), COMPOSITION, WHEN, entries=["pbsim-common"]
    )
    own = next(e for e in load_manifest().entries if e.id == "pbsim-common").install
    assert next(e for e in composed.entries if e.id == "pbsim-common").install == own


def test_a_pin_on_an_entry_with_no_git_install_is_refused() -> None:
    manifest = load_manifest()
    no_install = manifest.model_copy(
        update={
            "entries": [
                e.model_copy(update={"install": None}) if e.id == "pbsim-common" else e for e in manifest.entries
            ]
        }
    )
    problems = spec_problems(_with_pins({"pbsim-common": PIN}), no_install, bundled=False)
    assert any("pins 'pbsim-common', which does not install from a git commit" in p for p in problems)


def test_the_served_manifest_names_the_pinned_commit_of_a_git_entry() -> None:
    from compose_api.environments.manifests import annotated

    entry = next(e for e in load_manifest().entries if e.id == "pbsim-common")
    module = entry.module_roots[0] + ".probe"
    interfaces = {
        "$schema": "https://biosimulations.github.io/process-bigraph-lang/schemas/pbg-interfaces-1.schema.json",
        "schema_version": "pbg-interfaces/1",
        "environment": {"name": "t", "python": "3.12"},
        "components": [
            {
                "address": f"local:{module}.Probe",
                "name": "Probe",
                "module": module,
                "kind": "step",
                "class": "Probe",
                "config_schema": {},
                "inputs": {},
                "outputs": {},
            }
        ],
    }
    served = annotated(interfaces, load_manifest(), {"pbsim-common": PIN})
    assert served.components[0].registry_entry is not None
    assert served.components[0].registry_entry.id == "pbsim-common"
    assert served.components[0].registry_entry.commit == PIN
    unpinned = annotated(interfaces, load_manifest(), {})
    assert unpinned.components[0].registry_entry is not None
    assert unpinned.components[0].registry_entry.commit == (entry.install.commit if entry.install else None)
