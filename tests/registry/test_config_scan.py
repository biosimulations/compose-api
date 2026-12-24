"""config_scan.py against a real example (viva-pde-particle, before and after its pull request #67) and the ordinary
forms a config value takes on its way to a call. ``source_check --all`` runs it over the real registry entries."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from compose_api.environments import compliance
from compose_api.registry import config_scan
from compose_api.registry.config_scan import records_of, scan_module_root, scan_source, summarize

# The real pre-fix source, as it was on vivarium-collective/viva-pde-particle commit 227c307 (the parent of the
# merge commit 21dfe468455b3a8746b184469651494f4b06b4a4, "fix(ensemble): one Process class per trial function,
# nothing imported from config"), `git show 227c307:viva_pde_particle/ensemble.py`. Trimmed to the functions that
# matter for this check; the historical incident this is a positive control for.
_ENSEMBLE_BEFORE = textwrap.dedent('''
    import importlib
    from process_bigraph import Process


    def resolve(spec: str):
        """The callable named ``"package.module:function"``."""
        module, _, name = spec.partition(":")
        if not name:
            raise ValueError(f"trial must be 'module:function', got {spec!r}")
        return getattr(importlib.import_module(module), name)


    def _call(args):
        spec, seed, params = args
        return [float(v) for v in resolve(spec)(seed, **params)]


    class EnsembleRunner(Process):
        def update(self, state):
            values = run_trials(self.config["trial"], json.loads(self.config["params"]), self.seed_list,
                                 self.config["workers"])
            return {"values": values}
    ''')

# The real fixed source, `git show HEAD:viva_pde_particle/ensemble.py` on vivarium-collective/viva-pde-particle at
# the time of this scan: no import_module/getattr from config anywhere; `type(self).trial` is a hardcoded class
# attribute, not config-derived.
_ENSEMBLE_AFTER = textwrap.dedent("""
    import json
    from process_bigraph import Process


    def run_trials(trial, params, seeds, workers=0):
        return [trial(s, **params) for s in seeds]


    class EnsembleRunner(Process):
        trial = staticmethod(lambda seed, **p: [seed])

        def update(self, state):
            values = run_trials(type(self).trial, json.loads(self.config["params"]), self.seed_list,
                                 self.config["workers"])
            return {"values": values}
    """)


def test_the_real_pre_fix_ensemble_runner_is_flagged() -> None:
    findings = scan_source(_ENSEMBLE_BEFORE, "ensemble.py")
    sinks = {f.sink for f in findings}
    assert "importlib.import_module" in sinks
    assert "getattr" in sinks
    # the real danger: `resolve`'s own parameter reaches both sinks, independent of any one caller
    resolve_findings = [f for f in findings if f.line <= 12]
    assert resolve_findings, findings


def test_the_real_fix_is_not_flagged() -> None:
    assert scan_source(_ENSEMBLE_AFTER, "ensemble.py") == []


def test_the_bug_reintroduced_is_caught_again() -> None:
    """Mutation-style proof the other direction: start from the clean fixed version, put the config-driven import
    back, and confirm the scanner flags it again -- the scanner falsifies something specific, not nothing."""
    reintroduced = _ENSEMBLE_AFTER.replace(
        "trial = staticmethod(lambda seed, **p: [seed])",
        "trial = staticmethod(lambda seed, **p: [seed])\n\n    def _resolve(self):\n"
        '        return getattr(__import__(self.config["module"]), self.config["attr"])',
    )
    findings = scan_source(reintroduced, "ensemble.py")
    assert findings, "reintroducing the config-driven import was not caught"


@pytest.mark.parametrize(
    "code",
    [
        'import importlib\nimportlib.import_module("pbsim_common.simulators.copasi_process")',
        'x = getattr(self, "config_schema")',  # a literal attribute name, not config
        'import subprocess\nsubprocess.run(["echo", "hello"])',
        "def f(seed):\n    return seed + 1",  # a parameter used, but never reaching a sink at all
        'class C:\n    def update(self, state):\n        return {"x": self.config["not_a_sink_argument"]}',
    ],
)
def test_ordinary_code_is_not_flagged(code: str) -> None:
    assert scan_source(code, "clean.py") == []


def test_direct_config_read_as_the_argument_is_flagged_with_no_intermediate_variable() -> None:
    code = 'import importlib\nimportlib.import_module(self.config["module"])'
    (finding,) = scan_source(code, "f.py")
    assert finding.sink == "importlib.import_module"
    assert "config" in finding.detail


def test_eval_and_exec_on_a_parameter_are_flagged() -> None:
    code = textwrap.dedent("""
        def run(expression):
            return eval(expression)

        def run2(code_text):
            exec(code_text)
    """)
    sinks = {f.sink for f in scan_source(code, "f.py")}
    assert sinks == {"eval", "exec"}


def test_fetch_then_exec_nested_directly_is_flagged() -> None:
    code = 'import requests\nexec(requests.get(self.config["url"]).text)'
    (finding,) = scan_source(code, "f.py")
    assert finding.sink == "exec"
    assert "requests.get" in finding.detail


def test_subprocess_from_config_is_flagged() -> None:
    code = 'import subprocess\nsubprocess.Popen(self.config["cmd"])'
    (finding,) = scan_source(code, "f.py")
    assert finding.sink == "subprocess.Popen"


def test_a_plain_string_literal_sink_argument_is_never_tainted() -> None:
    code = 'import importlib\ndef f(name):\n    return importlib.import_module("os")'
    assert scan_source(code, "f.py") == []


def _checks(code: str) -> set[str]:
    return {f.check for f in scan_source(textwrap.dedent(code), "f.py")}


@pytest.mark.parametrize(
    "code",
    [
        "from importlib import import_module as im\nim(self.config['m'])",
        "import importlib as il\nil.import_module(self.config['m'])",
        "import importlib\nload = importlib.import_module\nload(self.config['m'])",
        "class C:\n def f(self):\n  cfg = self.config\n  return eval(cfg['x'])",
        "class C:\n def initialize(self, config):\n  self.fn = config['fn']\n def update(self):\n  eval(self.fn)",
        "a, b = self.config['a'], self.config['b']\neval(b)",
        "eval(f\"{self.config['x']}\")",
        "eval('x = ' + self.config['x'])",
        "eval(str(self.config['x']))",
        "for name in self.config['names']:\n eval(name)",
        "[eval(x) for x in self.config['xs']]",
        "y: str = self.config['x']\neval(y)",
        "if (y := self.config['x']):\n eval(y)",
        "names = []\nnames.append(self.config['x'])\neval(names[0])",
        "with open(self.config['p']) as handle:\n exec(handle.read())",
        "def f(**kwargs):\n eval(kwargs['x'])",
        "def f(*args):\n exec(*args)",
        "import importlib\nimportlib.import_module(name=self.config['m'])",
        "import subprocess\nsubprocess.run(['sh', '-c', self.config['c']])",
        "import subprocess as sp\nsp.check_output(args=self.config['c'])",
        "import os\nos.execvp(self.config['c'], [])",
        "import pydoc\npydoc.locate(self.config['x'])",
        "from pkgutil import resolve_name\nresolve_name(self.config['x'])",
        "import runpy\nrunpy.run_path(self.config['x'])",
        "import importlib.util\nimportlib.util.spec_from_file_location('m', self.config['p'])",
        "import builtins\nbuiltins.eval(self.config['x'])",
        "import importlib\ngetattr(importlib, 'import_module')(self.config['m'])",
        "import operator\noperator.attrgetter(self.config['x'])",
        "list(map(eval, self.config['xs']))",
        "import functools, importlib\nfunctools.partial(importlib.import_module, self.config['m'])",
        "import sympy\nsympy.sympify(self.config['x'])",
        "from sympy import S\nS(self.config['x'])",
        "import sympy as sp\nsp.parse_expr(self.config['x'])",
        "from sympy.parsing.sympy_parser import parse_expr\nparse_expr(self.config['x'])",
        "import sympy\nsympy.lambdify('t', self.config['x'])",
        "from sympy import sympify\nlist(map(sympify, self.config['xs']))",
        "def f(df, expression):\n return df.eval(expression)",
        "class C:\n def f(self):\n  self.table.eval(expr=self.config['x'])",
        "import pandas as pd\npd.eval(self.config['x'])",
        "class C(Base):\n def f(self):\n  return getattr(np, self.parameters['op'])",
        "class C(Base):\n def f(self):\n  name = self.parameters.get('op')\n  eval(name)",
    ],
)
def test_each_way_a_config_value_reaches_a_call_is_flagged(code: str) -> None:
    assert "config-driven-exec" in _checks(code)


@pytest.mark.parametrize(
    "code",
    [
        "import joblib\njoblib.load('x')",
        "from joblib import load\nload('x')",
        "import dill\ndill.loads(b'')",
        "import pickle as p\np.load(open('x', 'rb'))",
        "import pickle\npickle.Unpickler(open('x', 'rb')).load()",
        "import pandas as pd\npd.read_pickle('x')",
        "import yaml\nyaml.load('x')",
        "import yaml\nyaml.load('x', Loader=yaml.Loader)",
        "import yaml\nyaml.unsafe_load('x')",
        "import numpy as np\nnp.load('x', allow_pickle=True)",
        "import numpy as np\nnp.load('x', **options)",
        "import torch\ntorch.load('x')",
        "import jsonpickle\njsonpickle.decode('x')",
        "from jsonpickle import loads\nloads('x')",
    ],
)
def test_loads_that_can_run_code_are_flagged(code: str) -> None:
    assert _checks(code) == {"unsafe-deserialization"}


@pytest.mark.parametrize(
    "code",
    [
        "import yaml\nyaml.safe_load('x')",
        "import yaml\nyaml.load('x', Loader=yaml.SafeLoader)",
        "from yaml import CSafeLoader, load\nload('x', CSafeLoader)",
        "import numpy as np\nnp.load('x')",
        "import numpy as np\nnp.load('x', allow_pickle=False)",
        "import torch\ntorch.load('x', weights_only=True)",
        "import json\njson.load(open('x'))",
        "def f(model):\n model.eval()",
        "import ast\ndef f(x):\n ast.literal_eval(x)",
        "import sympy\nsympy.sympify('x + 1')",
    ],
)
def test_safe_loads_are_not_flagged(code: str) -> None:
    assert _checks(code) == set()


def test_a_bom_or_a_coding_line_does_not_hide_a_file(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_bytes(b"\xef\xbb\xbfeval(config['x'])\n")
    (package / "latin.py").write_bytes(b"# coding: latin-1\nname = '\xe9'\neval(config['x'])\n")
    found = {(f.component, f.check) for f in scan_module_root(package)}
    assert found == {("pkg", "config-driven-exec"), ("pkg.latin", "config-driven-exec")}


@pytest.mark.parametrize("content", [b"def (:\n", b"x = 1\x00\n", b"\xff\xfe broken"])
def test_a_file_that_cannot_be_parsed_is_never_clean(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "m.py").write_bytes(content)
    (finding,) = scan_module_root(tmp_path / "m.py")
    assert finding.check == "source-unscannable"


def test_a_root_with_no_source_is_never_clean(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    for root in (tmp_path / "empty", tmp_path / "gone"):
        assert [f.check for f in scan_module_root(root)] == ["source-unscannable"]


def test_what_uses_a_flagged_helper_is_flagged_through_imports_and_reexports(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("from .helpers import resolve\n")
    (package / "helpers.py").write_text("def resolve(spec):\n    return eval(spec)\n")
    (package / "steps.py").write_text(
        "from . import resolve\nfrom pkg import helpers\n\nTABLE = {'a': resolve}\n\n"
        "class A:\n    def update(self):\n        return resolve('1')\n\n"
        "class B:\n    def update(self):\n        return helpers.resolve('1')\n\n"
        "class C:\n    def update(self):\n        return TABLE['a']('1')\n\n"
        "class D(A):\n    pass\n\nclass Unrelated:\n    pass\n"
    )
    components = {f.component for f in scan_module_root(package)}
    assert components == {f"pkg.steps.{n}" for n in ("TABLE", "A", "B", "C", "D")} | {"pkg.helpers.resolve"}


def test_a_link_is_not_followed_and_is_never_clean(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "code.py").write_text("eval(config['x'])\n")
    (outside / "data.csv").write_text("a\n")
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "linked.py").symlink_to(outside / "code.py")
    (package / "sub").symlink_to(outside, target_is_directory=True)
    (package / "table.csv").symlink_to(outside / "data.csv")
    found = {(f.component, f.check) for f in scan_module_root(package)}
    assert found == {("pkg.linked", "source-unscannable"), ("pkg.sub", "source-unscannable")}


def test_a_root_that_is_itself_a_link_is_scanned(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "m.py").write_text("eval(config['x'])\n")
    (tmp_path / "pkg").symlink_to(tmp_path / "real", target_is_directory=True)
    assert [f.component for f in scan_module_root(tmp_path / "pkg")] == ["pkg.m"]


@pytest.mark.parametrize("safe_path", ["", "1"])
def test_the_script_finds_its_roots_with_and_without_a_safe_path(tmp_path: Path, safe_path: str) -> None:
    """With a safe path the script's folder is not on ``sys.path``, so its first entry is a real one."""
    (tmp_path / "rooted.py").write_text("def f(x):\n    eval(x)\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONSAFEPATH": safe_path}
    result = subprocess.run(  # noqa: S603
        [sys.executable, config_scan.__file__, "rooted"],
        input="{}",
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert [r["component"] for r in json.loads(result.stdout)["source_findings"]] == ["rooted.f"]


def test_a_long_component_name_is_cut_short() -> None:
    long = "pkg." + "a" * 5000
    finding = config_scan.Finding("f.py", 1, "eval", "a config value", module=long)
    (record,) = summarize([finding])
    assert record["component"] == long[: config_scan.MAX_COMPONENT]
    judged = compliance.source_findings({"source_findings": [{**record, "component": long}]}, ["pkg"])
    assert [f.component for f in judged] == [long[: config_scan.MAX_COMPONENT]]


def test_a_long_chain_of_users_is_followed_to_its_end_in_time(tmp_path: Path) -> None:
    length = 3000
    chain = "".join(f"def f{i}(x):\n    return f{i - 1}(x)\n" for i in range(1, length))
    (tmp_path / "chain.py").write_text("def f0(x):\n    return eval(x)\n" + chain)
    records = records_of(["chain"], lambda root: [tmp_path / "chain.py"])
    assert {r["check"] for r in records} == {"config-driven-exec"}
    assert len(records) == length
