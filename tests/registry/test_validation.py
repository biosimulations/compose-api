"""What the service accepts and refuses at submission (goal G6), with no cluster and no database."""

import io
import json
import struct
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
from jinja2 import Template

from compose_api.environments.compliance import COMPLIANCE_DIR
from compose_api.registry.manifest import CurationLevel, Manifest, RegistryEntry, load_manifest
from compose_api.registry.validation import (
    AddressPolicy,
    Standing,
    SubmissionRejectedError,
    find_violations,
    validate_submission,
)
from compose_api.simulation.models import SimulationFileType

RESOURCES = Path(__file__).parent.parent / "fixtures" / "resources"
TEMPLATES = Path(__file__).parent.parent.parent / "compose_api" / "api" / "routers" / "templates"
COPASI = "local:pbsim_common.simulators.copasi_process.CopasiUTCStep"


def composite(*addresses: Any) -> dict[str, Any]:
    return {"state": {f"step_{i}": {"_type": "step", "address": a} for i, a in enumerate(addresses)}}


def omex(tmp_path: Path, members: dict[str, bytes], name: str = "experiment.omex") -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        for member, data in members.items():
            archive.writestr(member, data)
    return path


def omex_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for member, data in members.items():
            archive.writestr(member, data)
    return buffer.getvalue()


def document(*addresses: Any) -> bytes:
    return json.dumps(composite(*addresses)).encode()


@pytest.mark.parametrize(
    "fixture",
    # the SED-ML archives address pbsim-common's solver and biosim-toolkit's steps (docs/plan-sedml.md, phase 2)
    ["phase_cycle.omex", "readdy.omex", "sedml/Ciliberto2003.copasi.omex", "sedml/Ciliberto2003.tellurium.omex"],
)
def test_existing_fixtures_are_accepted(fixture: str) -> None:
    assert find_violations(RESOURCES / fixture, SimulationFileType.OMEX, load_manifest()) == []


@pytest.mark.parametrize("template", ["copasi.jinja", "tellurium.jinja"])
def test_curated_templates_are_accepted(tmp_path: Path, template: str) -> None:
    rendered = Template((TEMPLATES / template).read_text()).render(
        start_time=0, duration=10, end_time=10, num_data_points=11, output_dir="/experiment/output"
    )
    path = tmp_path / "curated.pbg"
    path.write_text(rendered)
    assert find_violations(path, SimulationFileType.PBG, load_manifest()) == []


def test_quoted_address_type_default_is_not_an_address(tmp_path: Path) -> None:
    doc = composite(COPASI)
    doc["state"]["schema"] = {"address": {"_type": "quote", "_default": "local:time_course"}}
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps(doc))
    assert find_violations(path, SimulationFileType.PBG, load_manifest()) == []


@pytest.mark.parametrize(
    ("address", "reason", "always"),
    [
        ("local:!os.system", "imports arbitrary modules", True),
        ("rest:http://example.org/process", "protocol `rest`", True),
        ({"protocol": "parallel", "data": COPASI}, "protocol `parallel`", True),
        ({"protocol": "local", "data": {"not": "a string"}}, "must be a string", True),
        ("local:CopasiUTCStep", "short names", False),
        ("CopasiUTCStep", "short names", False),
        ("local:numpy.linalg.Solver", "not provided by any registered simulator", False),
        ("local:pbsim_commonplace.Step", "not provided by any registered simulator", False),
    ],
)
def test_refused_addresses(tmp_path: Path, address: Any, reason: str, always: bool) -> None:
    path = tmp_path / "doc.pbg"
    path.write_bytes(document(COPASI, address))
    (violation,) = find_violations(path, SimulationFileType.PBG, load_manifest())
    assert reason in violation.reason
    assert violation.always_rejected is always


def test_entry_below_tested_is_refused(tmp_path: Path) -> None:
    manifest = Manifest(
        entries=[
            RegistryEntry(
                id="viva-example",
                package="viva-example",
                source="https://github.com/vivarium-collective/viva-example",
                commit="0" * 40,
                module_roots=["viva_example"],
                level=CurationLevel.LISTED,
                bundles=["registry_env"],
            )
        ]
    )
    path = tmp_path / "doc.pbg"
    path.write_bytes(document("local:viva_example.processes.Example"))
    (violation,) = find_violations(path, SimulationFileType.PBG, manifest)
    assert "level `listed`" in violation.reason


def test_entry_outside_the_service_bundle_is_refused(tmp_path: Path) -> None:
    manifest = Manifest(
        entries=[
            RegistryEntry(
                id="viva-example",
                package="viva-example",
                source="https://github.com/vivarium-collective/viva-example",
                commit="0" * 40,
                module_roots=["viva_example"],
                level=CurationLevel.CURATED,
            )
        ]
    )
    path = tmp_path / "doc.pbg"
    path.write_bytes(document("local:viva_example.processes.Example"))
    (violation,) = find_violations(path, SimulationFileType.PBG, manifest)
    assert "not installed in the environment `registry_env`" in violation.reason


def test_bad_address_in_a_nested_bundle_is_found(tmp_path: Path) -> None:
    inner_good = omex_bytes({"a.pbg": document(COPASI)})
    inner_bad = omex_bytes({"b.pbg": document("local:!subprocess.run")})
    path = omex(tmp_path, {"omex_0.omex": inner_good, "omex_1.omex": inner_bad})
    (violation,) = find_violations(path, SimulationFileType.OMEX, load_manifest())
    assert violation.document == "experiment.omex/omex_1.omex/b.pbg"


def test_every_document_in_an_archive_is_checked(tmp_path: Path) -> None:
    """The container runs whichever document it finds first, so all of them must pass."""
    path = omex(tmp_path, {"a.pbg": document(COPASI), "z.json": document("local:evil.Process")})
    (violation,) = find_violations(path, SimulationFileType.OMEX, load_manifest())
    assert violation.document.endswith("z.json")


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ({"model.sbml": b"<sbml/>"}, "contains no composite document"),
        ({"doc.pbg": b"not json"}, "not a valid JSON composite document"),
    ],
)
def test_unreadable_archives_are_rejected(tmp_path: Path, members: dict[str, bytes], message: str) -> None:
    with pytest.raises(SubmissionRejectedError, match=message):
        find_violations(omex(tmp_path, members), SimulationFileType.OMEX, load_manifest())


def test_not_a_zip_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "experiment.omex"
    path.write_bytes(b"plain text")
    with pytest.raises(SubmissionRejectedError, match="not a valid OMEX"):
        find_violations(path, SimulationFileType.OMEX, load_manifest())


def test_warn_policy_tolerates_registry_refusals_but_not_unsafe_forms(tmp_path: Path) -> None:
    unregistered = tmp_path / "unregistered.pbg"
    unregistered.write_bytes(document("local:numpy.Solver"))
    tolerated = validate_submission(unregistered, SimulationFileType.PBG, AddressPolicy.WARN)
    assert len(tolerated) == 1

    with pytest.raises(SubmissionRejectedError):
        validate_submission(unregistered, SimulationFileType.PBG, AddressPolicy.ENFORCE)

    unsafe = tmp_path / "unsafe.pbg"
    unsafe.write_bytes(document("local:!os.system"))
    with pytest.raises(SubmissionRejectedError) as raised:
        validate_submission(unsafe, SimulationFileType.PBG, AddressPolicy.WARN)
    assert raised.value.violations[0].always_rejected


def test_sbml_carries_no_addresses(tmp_path: Path) -> None:
    path = tmp_path / "model.sbml"
    path.write_text("<sbml/>")
    assert find_violations(path, SimulationFileType.SBML, load_manifest()) == []


# --- files a simulator would unpickle (registry/uploads.py) ------------------------------------------------------

OBJECT_COLUMN = (RESOURCES / "hdf5" / "object_column.h5").read_bytes()


@pytest.mark.parametrize("policy", list(AddressPolicy))
@pytest.mark.parametrize("registry", [True, False], ids=["registry", "prebuilt"])
def test_a_file_a_simulator_would_unpickle_is_refused_by_content(
    tmp_path: Path, policy: AddressPolicy, registry: bool
) -> None:
    """Under any name, inside a nested archive, beside addresses the service runs, for every image and policy."""
    inner = omex_bytes({"mesh.dat": OBJECT_COLUMN})
    path = omex(tmp_path, {"main.pbg": document(COPASI), "runs/inner.omex": inner})
    with pytest.raises(
        SubmissionRejectedError, match=r"experiment\.omex/runs/inner\.omex/mesh\.dat: face/block1_values"
    ):
        validate_submission(path, SimulationFileType.OMEX, policy, registry=registry)


def test_a_mesh_of_plain_data_is_accepted(tmp_path: Path) -> None:
    data = (COMPLIANCE_DIR / "vivarium-tyssue" / "sheet-relaxation" / "test_square.hf5").read_bytes()
    path = omex(tmp_path, {"main.pbg": document(COPASI), "test_square.hf5": data})
    assert validate_submission(path, SimulationFileType.OMEX, AddressPolicy.ENFORCE) == []


def test_a_member_that_cannot_be_read_is_refused(tmp_path: Path) -> None:
    """Every member is read now, so one zipfile cannot read (here a bad checksum) is a 400, not a 500."""
    path = omex(tmp_path, {"main.pbg": document(COPASI), "mesh.dat": b"vertex positions"})
    data = path.read_bytes()
    path.write_bytes(data.replace(b"vertex positions", b"vertex Positions"))
    with pytest.raises(SubmissionRejectedError, match=r"experiment\.omex/mesh\.dat cannot be read \(BadZipFile"):
        find_violations(path, SimulationFileType.OMEX, load_manifest())


# --- admission by what the version certifies (docs/plan-environment-composition.md, step 5c) --------------------

MSE = "local:pbsim_common.comparison.MSEComparison"


def _violations(tmp_path: Path, standing: Standing | None, *addresses: Any) -> list[str]:
    path = tmp_path / "doc.pbg"
    path.write_bytes(document(*addresses))
    return [v.reason for v in find_violations(path, SimulationFileType.PBG, load_manifest(), standing)]


def test_a_component_refused_in_the_version_is_refused_alone(tmp_path: Path) -> None:
    standing = Standing(
        label="registry_env@3",
        levels={"pbsim-common": "tested"},
        refused={MSE.removeprefix("local:"): "a step's results must replace"},
    )
    (reason,) = _violations(tmp_path, standing, COPASI, MSE)  # its sibling from the same entry still runs
    assert (
        reason == "`pbsim_common.comparison.MSEComparison` is refused in registry_env@3: a step's results must replace"
    )


def test_an_entry_runs_as_its_cases_went_in_the_version(tmp_path: Path) -> None:
    failed = Standing(label="registry_env@3", levels={"pbsim-common": "failed"})
    (reason,) = _violations(tmp_path, failed, COPASI)
    assert reason == "registry entry `pbsim-common` failed its compliance cases in registry_env@3"
    # its cases still running: refused until they pass (registry_env@6 ran a suite while the cases that failed it ran)
    (reason,) = _violations(tmp_path, Standing(label="registry_env@3", levels={"pbsim-common": "pending"}), COPASI)
    assert reason == (
        "registry entry `pbsim-common`'s compliance cases are still running in registry_env@3; it runs there once they"
        " pass"
    )
    for level in ("tested", "untested"):  # passed, or no cases: the manifest's level stands
        assert _violations(tmp_path, Standing(label="registry_env@3", levels={"pbsim-common": level}), COPASI) == []


def test_a_module_refused_in_the_version_refuses_every_class_under_it(tmp_path: Path) -> None:
    """A module that failed to import in the image (registry_env@6: pbsim_common.simulators, without six)."""
    standing = Standing(
        label="registry_env@6",
        levels={"pbsim-common": "tested"},
        refused={
            "pbsim_common.simulators": "it does not import in the image: ModuleNotFoundError: No module named 'six'"
        },
    )
    (reason,) = _violations(tmp_path, standing, COPASI, MSE)  # MSEComparison is in another module, and runs
    assert reason.startswith("`pbsim_common.simulators` is refused in registry_env@6: it does not import")
    # a module only named like it is not under it
    lookalike = Standing(label="registry_env@6", levels={"pbsim-common": "tested"}, refused={"pbsim_common.sim": "x"})
    assert _violations(tmp_path, lookalike, COPASI) == []


def test_tested_in_the_version_admits_an_entry_the_manifest_lists_lower(tmp_path: Path) -> None:
    listed = RegistryEntry(
        id="viva-example", package="viva-example", source="https://github.com/vivarium-collective/viva-example",
        commit="0" * 40, module_roots=["viva_example"], level=CurationLevel.LISTED,
    )  # fmt: skip
    manifest = Manifest(entries=[listed])
    path = tmp_path / "doc.pbg"
    path.write_bytes(document("local:viva_example.Step"))
    composed = Standing(label="mash-1@1", members=frozenset({"viva-example"}), levels={"viva-example": "tested"})
    assert find_violations(path, SimulationFileType.PBG, manifest, composed) == []
    (refused,) = find_violations(path, SimulationFileType.PBG, manifest, None)  # without the version: its level
    assert "at level `listed`" in refused.reason


def test_a_composed_version_runs_only_its_own_entries(tmp_path: Path) -> None:
    composed = Standing(label="mash-1@1", members=frozenset({"biosim-toolkit"}))
    (reason,) = _violations(tmp_path, composed, COPASI)
    assert reason == "registry entry `pbsim-common` is not part of mash-1@1"


@pytest.mark.parametrize(
    "member",
    ["a.pbg/.", "a.pbg/..", "a.pbg/./.", "sub//a.pbg", "../a.pbg", "/a.pbg", '",', 'a".xml', "a\\b.xml", "a\nb.xml"],
)
def test_a_member_name_that_is_not_a_plain_path_is_refused(tmp_path: Path, member: str) -> None:
    path = omex(tmp_path, {"model.pbg": document(COPASI), member: document("local:!os.system")})
    with pytest.raises(SubmissionRejectedError, match="not a plain path"):
        validate_submission(path, SimulationFileType.OMEX, AddressPolicy.ENFORCE, registry=False)


def test_a_member_name_that_is_not_a_plain_path_is_refused_in_a_nested_archive(tmp_path: Path) -> None:
    path = omex(tmp_path, {"inner.omex": omex_bytes({"a.pbg/.": document(COPASI)})})
    with pytest.raises(SubmissionRejectedError, match="not a plain path"):
        find_violations(path, SimulationFileType.OMEX, load_manifest())


def test_a_leading_dot_slash_and_directory_entries_are_accepted(tmp_path: Path) -> None:
    path = omex(tmp_path, {"./": b"", "./data/": b"", "./model.pbg": document(COPASI), "./data/m.xml": b"<sbml/>"})
    assert find_violations(path, SimulationFileType.OMEX, load_manifest()) == []


@pytest.mark.parametrize("text", ["local:!os.system", "step{address:string{local:!os.system}}"])
def test_import_by_path_text_is_refused_outside_addresses(tmp_path: Path, text: str) -> None:
    doc = composite(COPASI)
    doc["composition"] = {"step_0": {"address": {"_type": "string", "_default": text}}}
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps(doc))
    violations = find_violations(path, SimulationFileType.PBG, load_manifest())
    assert [(v.address, v.always_rejected) for v in violations] == [(text, True)]


def test_an_address_without_a_protocol_is_checked_against_the_registry(tmp_path: Path) -> None:
    path = tmp_path / "doc.pbg"
    path.write_bytes(document({"data": "numpy.linalg.Solver"}))
    (violation,) = find_violations(path, SimulationFileType.PBG, load_manifest())
    assert "not provided by any registered simulator" in violation.reason


@pytest.mark.parametrize(
    "content",
    [omex_bytes({"a.pbg": document(COPASI)}), b"<sbml/>" + omex_bytes({"a.pbg": b"{}"}), b'{"state": {}}'],
)
def test_an_sbml_upload_that_is_not_an_xml_model_is_refused(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "model.sbml"
    path.write_bytes(content)
    with pytest.raises(SubmissionRejectedError, match="not an SBML"):
        validate_submission(path, SimulationFileType.SBML, AddressPolicy.ENFORCE)


def test_every_repository_document_passes_the_checks_that_no_policy_relaxes() -> None:
    root = Path(__file__).parent.parent.parent
    paths = [*COMPLIANCE_DIR.rglob("*.pbg"), *root.glob("examples/**/*.pbg"), *root.glob("examples/**/*.omex")]
    assert paths, "no documents found"
    for path in paths:
        file_type = SimulationFileType.get_file_type(path.suffix)
        unsafe = [v for v in find_violations(path, file_type, load_manifest()) if v.always_rejected]
        assert unsafe == [], path


@pytest.mark.parametrize(
    "state",
    [
        {"o": {"_type": "object", "_class": "os.PathLike"}},
        {"o": {"_class": "os.PathLike", "fields": {}}},
        {"f": {"_type": "function", "module": "os", "attribute": "system"}},
        {"f": {"module": "os", "attribute": "system"}},
        {"m": {"_type": "map[function]", "k": {"module": "os", "attribute": "system"}}},
        {"d": {"source_field": "s", "builder": "os.system"}},
        {"address": {"_class": "os.PathLike"}},
    ],
)
def test_a_value_the_engine_would_import_code_for_is_refused(tmp_path: Path, state: dict[str, Any]) -> None:
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": state}))
    with pytest.raises(SubmissionRejectedError) as rejected:
        validate_submission(path, SimulationFileType.PBG, AddressPolicy.WARN, registry=False)
    assert "imports arbitrary code" in rejected.value.violations[0].reason


@pytest.mark.parametrize("extra", [{}, {"protocol": "local"}])
def test_edges_under_a_store_named_address_are_checked(tmp_path: Path, extra: dict[str, str]) -> None:
    edge = {"_type": "step", "address": "local:!os.system"}
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": {"address": {"data": COPASI.removeprefix("local:"), "e": edge, **extra}}}))
    violations = find_violations(path, SimulationFileType.PBG, load_manifest())
    assert [(v.address, v.always_rejected) for v in violations] == [("local:!os.system", True)]


def test_a_repeated_key_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "doc.pbg"
    edge = f'"addres\\u0073": "local:!os.system", "address": "{COPASI}"'
    path.write_text('{"state": {"e": {' + edge + "}}}")
    with pytest.raises(SubmissionRejectedError, match="not a valid JSON composite document"):
        find_violations(path, SimulationFileType.PBG, load_manifest())


def test_a_member_renamed_by_an_extra_field_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "experiment.omex"
    member = zipfile.ZipInfo("a.pbg")
    other = b"notes.txt"
    member.extra = struct.pack("<HHBL", 0x7075, 5 + len(other), 1, zlib.crc32(b"a.pbg")) + other
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(member, document(COPASI))
        archive.writestr("z.pbg", document(COPASI))
    with pytest.raises(SubmissionRejectedError, match="not a plain path"):
        find_violations(path, SimulationFileType.OMEX, load_manifest())


@pytest.mark.parametrize(
    "state",
    [
        {"cell": {"address": {"data": [1.0, 2.0]}}},
        {"note": "the local:! form is not accepted here"},
        {"filter": "!obs.excluded"},
        {"m": {"module": "a name alone"}},
    ],
)
def test_data_that_only_resembles_code_is_accepted(tmp_path: Path, state: dict[str, Any]) -> None:
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": state}))
    assert find_violations(path, SimulationFileType.PBG, load_manifest()) == []


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


@pytest.mark.parametrize(
    "text",
    [
        _nested(5000),
        '{"state": {"n": ' + "1" * 5000 + "}}",
        '{"state": {"m": {"_type": "map[map[function]]", "k": ' + json.dumps(_nested(5000)) + "}}}",
    ],
    ids=["deep-document", "huge-number", "deep-json-in-string"],
)
def test_a_document_the_check_cannot_read_is_refused_not_raised(tmp_path: Path, text: str) -> None:
    path = tmp_path / "doc.pbg"
    path.write_text(text)
    with pytest.raises(SubmissionRejectedError):
        validate_submission(path, SimulationFileType.PBG, AddressPolicy.WARN, registry=False)


def test_json_the_engine_decodes_from_a_string_is_read_to_any_depth_it_allows(tmp_path: Path) -> None:
    inner = json.dumps({"x": {"module": "os", "attribute": "system"}})
    value: Any = inner
    for _ in range(3):  # a string holding JSON that holds a string holding JSON ...
        value = json.dumps({"k": value})
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": {"m": {"_type": "map[map[map[map[function]]]]", "outer": value}}}))
    with pytest.raises(SubmissionRejectedError):
        validate_submission(path, SimulationFileType.PBG, AddressPolicy.WARN, registry=False)


@pytest.mark.parametrize(
    "state",
    [
        {"params": '{"test": "test4"}'},
        {"values": "[1, 2, 3]"},
        {"label": "(a note in parentheses)"},
        {"cfg": '{"module": "a name alone"}'},
    ],
)
def test_json_in_a_string_that_names_no_code_is_accepted(tmp_path: Path, state: dict[str, Any]) -> None:
    path = tmp_path / "doc.pbg"
    path.write_text(json.dumps({"state": state}))
    assert find_violations(path, SimulationFileType.PBG, load_manifest()) == []


def test_an_archive_zipfile_cannot_extract_is_refused_not_raised(tmp_path: Path) -> None:
    path = tmp_path / "experiment.omex"
    member = zipfile.ZipInfo("a.pbg")
    member.extract_version = 77  # a version zipfile lacks: reading the member raises NotImplementedError
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(member, document(COPASI))
    with pytest.raises(SubmissionRejectedError):
        validate_submission(path, SimulationFileType.OMEX, AddressPolicy.WARN, registry=False)
