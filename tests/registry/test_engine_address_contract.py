"""The validator and the engine agree on what an ``address`` names.

``registry/validation.py`` reads addresses from the JSON of a submission; the engine resolves them when it builds the
``Composite``. Each form below is built by the real engine: building it imports a module by path, so the
validator must refuse the document. Every form listed must reach the import, so none passes by testing nothing.
"""

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from process_bigraph import Composite, allocate_core

from compose_api.registry.manifest import load_manifest
from compose_api.registry.validation import find_violations
from compose_api.simulation.models import SimulationFileType

MODULE = "address_contract_probe"
TARGET = f"!{MODULE}.Probe"
PROBE = """
from process_bigraph import Step

class Probe(Step):
    config_schema = {}
    def inputs(self): return {}
    def outputs(self): return {}
    def update(self, state): return {}
"""

ADDRESS_FORMS: list[Any] = [
    pytest.param(f"local:{TARGET}", id="string"),
    pytest.param(TARGET, id="string-without-protocol"),
    pytest.param({"protocol": "local", "data": TARGET}, id="mapping"),
    pytest.param({"data": TARGET}, id="mapping-without-protocol"),
    pytest.param({"_type": "quote", "data": TARGET}, id="mapping-with-type"),
]


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / f"{MODULE}.py").write_text(PROBE)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, MODULE, raising=False)


def engine_imports(document: dict[str, Any]) -> bool:
    with contextlib.suppress(Exception):  # a form the engine cannot build may still have imported the module first
        Composite(json.loads(json.dumps(document)), core=allocate_core())
    return MODULE in sys.modules


@pytest.mark.usefixtures("probe")
@pytest.mark.parametrize("edge_type", ["step", "process"])
@pytest.mark.parametrize("address", ADDRESS_FORMS)
def test_an_address_the_engine_imports_is_refused(tmp_path: Path, address: Any, edge_type: str) -> None:
    document = {"state": {"edge": {"_type": edge_type, "address": address}}}
    path = tmp_path / "document.pbg"
    path.write_text(json.dumps(document))
    violations = find_violations(path, SimulationFileType.PBG, load_manifest())

    assert engine_imports(document), f"{address!r} no longer makes the engine import: this form tests nothing"
    assert violations, f"the engine imports a module for {address!r}, and the validator accepts it"


def _wrapped(inner: str) -> dict[str, Any]:
    """A value the engine decodes from a string: `outer` is typed `map[map[...]]`, so its JSON text is realized."""
    return {"state": {"m": {"_type": "map[map[process]]", "outer": inner}}}


_FUNCTION = {"module": MODULE, "attribute": "Probe"}
_OBJECT = {"_class": f"{MODULE}.Probe", "_schema": {}, "fields": {}}
# the address is written `local:\u0021...` in the inner JSON text, which the engine decodes to `local:!...`
_EDGE = (
    '{"p": {"_type": "process", "address": "local:\\u0021' + MODULE + '.Probe",'
    ' "config": {}, "inputs": {}, "outputs": {}}}'
)

TYPE_AND_STRING_FORMS: list[Any] = [
    pytest.param({"state": {"o": {"_type": f"object[{MODULE}.Probe]"}}}, id="object-type-string"),
    pytest.param({"schema": {"o": f"object[{MODULE}.Probe]"}, "state": {"o": {}}}, id="object-type-in-schema"),
    pytest.param(
        {"state": {"m": {"_type": "map[map[function]]", "outer": json.dumps({"inner": _FUNCTION})}}},
        id="function-in-json-string",
    ),
    pytest.param(
        {"state": {"m": {"_type": "map[map[object]]", "outer": json.dumps({"inner": _OBJECT})}}},
        id="object-in-json-string",
    ),
    pytest.param(
        {"state": {"m": {"_type": "map[list[function]]", "outer": json.dumps([_FUNCTION])}}},
        id="function-in-json-list-string",
    ),
    pytest.param(_wrapped(_EDGE), id="escaped-address-in-json-string"),
    pytest.param(
        {
            "schema": {"a": "map[tuple[function],string]"},
            "state": {"a": {json.dumps([_FUNCTION]): "x"}},
        },
        id="function-in-a-map-key",
    ),
    pytest.param(
        {
            "schema": {"a": "map[tuple[object],string]"},
            "state": {"a": {json.dumps([_OBJECT]): "x"}},
        },
        id="object-in-a-map-key",
    ),
    pytest.param(
        {
            "schema": {"a": "map[tuple[function],string]"},
            "state": {"a": json.dumps({json.dumps([_FUNCTION]): "y"})},
        },
        id="function-in-a-map-key-inside-a-json-string",
    ),
]


@pytest.mark.usefixtures("probe")
@pytest.mark.parametrize("document", TYPE_AND_STRING_FORMS)
def test_a_form_the_engine_imports_through_a_type_or_a_string_is_refused(
    tmp_path: Path, document: dict[str, Any]
) -> None:
    path = tmp_path / "document.pbg"
    path.write_text(json.dumps(document))
    violations = find_violations(path, SimulationFileType.PBG, load_manifest())

    assert engine_imports(document), "the engine no longer imports for this form: it tests nothing"
    assert violations, "the engine imports a module for this document, and the validator accepts it"
