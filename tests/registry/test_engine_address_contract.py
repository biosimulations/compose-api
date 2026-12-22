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
