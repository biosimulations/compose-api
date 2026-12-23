"""Compliance: what certifies a registry entry in an environment version (docs/plan-environment-composition.md, C3,
step 5).

Two kinds of check, both about the entry's *process classes* (what wraps a library), never the library itself:

- **Generic interface checks**, applied to every component from what its image read back (its interfaces and the type
  tables its entries declare), with no run: :func:`port_findings`. Today one rule, the overwrite bug of
  pbsim_common#21: a step reports a result, so an output port whose type adds (``float``, ``integer``) or appends
  (``list``) an update into the store, rather than replacing it, accumulates its results when the step fires again.
- **Cases**: small composites kept with the entry (``registry/compliance/<entry>/<case>/case.yaml``, the document and
  the files it reads), run in the version, their results checked against expectations: :func:`load_cases`,
  :func:`evaluate`.

An entry is ``tested`` in a version when its cases pass there (the level a version earns is recorded per entry and
version, EV5); a component a generic check fails is refused there on its own, and the entry's other components still
run (``admission.py``). This module decides, the routes and the worker run it (step 5b).
"""

import csv
import io
import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from compose_api.registry import config_scan

COMPLIANCE_DIR = Path(__file__).parent.parent / "registry" / "compliance"

# --- generic interface checks ----------------------------------------------------------------------------------------

# What a store does with an update, by the leaf type of its port (bigraph-schema's apply): these add it or append it.
_ADDS = {"float", "integer", "number", "int", "length", "time", "concentration", "count", "array"}
_APPENDS = {"list", "set"}
_REPLACES = {"overwrite", "string", "boolean", "enum", "maybe_overwrite", "quote", "const"}
_CONTAINERS = {"map", "tree", "maybe", "wrap"}


def _split(expression: str) -> tuple[str, list[str]]:
    """``map[list[float]]`` -> (``map``, [``list[float]``]); a bare name has no arguments."""
    expression = expression.strip()
    if "[" not in expression or not expression.endswith("]"):
        return expression, []
    head, _, inner = expression.partition("[")
    args, depth, current = [], 0, ""
    for char in inner[:-1]:
        if char == "," and depth == 0:
            args.append(current)
            current = ""
            continue
        depth += {"[": 1, "]": -1}.get(char, 0)
        current += char
    args.append(current)
    return head.strip(), [a.strip() for a in args if a.strip()]


#: what judging one read-back's ports may cost: one per type visited, plus what each visit reads and writes (the
#: expression's characters, a dict's keys, the path it extends: the text of any leaf it finds). A builder's read-back is
#: untrusted (docs/plan-builder-versions.md, B5), and a type table may name one type twice in an expression
#: (``tuple[T, T]``), so the leaves a small table reaches can grow exponentially with its size
MAX_TYPE_WORK = 1_000_000
#: the deepest a type is followed: nested expressions (``list[list[...]]``) and names naming names
MAX_TYPE_DEPTH = 64


class TypesTooComplexError(ValueError):
    """A read-back whose port types cannot be judged within ``MAX_TYPE_WORK`` and ``MAX_TYPE_DEPTH``."""


def _size(schema: object) -> int:
    """What visiting ``schema`` reads: an expression's characters, or a dict's keys (each walked, or passed over)."""
    if isinstance(schema, str):
        return len(schema)
    if isinstance(schema, dict):
        return sum(1 + len(str(key)) for key in schema)
    return 0


@dataclass
class _Leaves:
    """Finds where an update adds or appends instead of replacing, within one budget for every port it judges."""

    named: dict[str, Any]  # the environment's type tables, by name
    work_left: int = MAX_TYPE_WORK

    def of(self, schema: object, path: str = "", seen: frozenset[str] = frozenset(), depth: int = 0) -> list[str]:
        # a budget spent is said in the service's own words only: the read-back's names are untrusted, and may be long
        self.work_left -= 1 + len(path) + _size(schema)
        if self.work_left < 0:
            raise TypesTooComplexError(f"its port types are too large to judge (over {MAX_TYPE_WORK} steps)")
        if depth > MAX_TYPE_DEPTH:
            raise TypesTooComplexError(f"its port types are nested too deep to judge (over {MAX_TYPE_DEPTH} levels)")
        if isinstance(schema, dict):
            return self._of_dict(schema, path, seen, depth)
        if not isinstance(schema, str):
            return []
        head, args = _split(schema)
        if head in _ADDS or head in _APPENDS:
            return [f"{path or '(port)'}: {schema} ({'adds' if head in _ADDS else 'appends'})"]
        if head in _CONTAINERS:
            return [leaf for a in args[-1:] for leaf in self.of(a, f"{path}[*]", seen, depth + 1)]
        if head == "tuple":
            return [leaf for i, a in enumerate(args) for leaf in self.of(a, f"{path}[{i}]", seen, depth + 1)]
        if head in self.named and head not in seen and head not in _REPLACES:
            return self.of(self.named[head], path, seen | {head}, depth + 1)
        return []  # replaces (overwrite, string, ...), or not judged (any, an unknown name)

    def _of_dict(self, schema: dict[str, Any], path: str, seen: frozenset[str], depth: int) -> list[str]:
        if "_type" in schema:
            return self.of(schema["_type"], path, seen, depth + 1)
        return [
            leaf
            for key, value in schema.items()
            if not str(key).startswith("_")
            for leaf in self.of(value, f"{path}.{key}" if path else str(key), seen, depth + 1)
        ]


def accumulating_leaves(
    schema: object, named: dict[str, Any], path: str = "", seen: frozenset[str] = frozenset()
) -> list[str]:
    """Where in ``schema`` (a type expression, or a dict of them) an update adds or appends instead of replacing:
    ``path: type`` for each such leaf. ``named`` resolves type names (the environment's type tables); an unknown name
    or ``any`` is not judged. `TypesTooComplexError` past ``MAX_TYPE_WORK`` or ``MAX_TYPE_DEPTH``."""
    return _Leaves(named).of(schema, path, seen)


class Finding(BaseModel):
    """What a generic check found in one component; ``accepted``, the reason its entry accepts a failure
    (``accept``)."""

    component: str
    check: str
    severity: Literal["fail", "warn"]
    detail: str
    accepted: str | None = None


def accept(findings: list[Finding], accepted: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """The findings, each one a recorded acceptance names (the same component and check) marked with its reason:
    a version's own (``contents.recorded_acceptances``), whose evidence its lock checked. It stays on the record; it no
    longer refuses the component (``refuses``)."""
    reasons = {(str(a["component"]), str(a["check"])): str(a["reason"]) for a in accepted}
    return [
        f.model_copy(update={"accepted": reasons[(f.component, f.check)]}) if (f.component, f.check) in reasons else f
        for f in findings
    ]


def refuses(finding: Mapping[str, Any]) -> bool:
    """Whether a recorded finding refuses its component: a failure its entry did not accept."""
    return finding.get("severity") == "fail" and not finding.get("accepted")


def refused(findings: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """The components a version's findings refuse, each with why: admission and the compliance report alike."""
    return {str(f["component"]): str(f.get("detail", f.get("check", ""))) for f in findings if refuses(f)}


def port_findings(interfaces: dict[str, Any], named: dict[str, Any], module_roots: list[str]) -> list[Finding]:
    """The generic interface checks, over the components of an interface manifest (``pbg-interfaces/1``) under
    ``module_roots``: a step whose output ports accumulate fails ``step-outputs-replace``. Judging the whole read-back
    costs at most ``MAX_TYPE_WORK`` and goes at most ``MAX_TYPE_DEPTH`` deep; past either, the step being judged and
    every step after it fail too, unjudged (closed, never open)."""
    findings: list[Finding] = []
    leaves_of = _Leaves(named)  # one budget for the whole read-back
    unjudged: str | None = None  # why judging stopped
    for component in interfaces.get("components", []):
        if not isinstance(component, dict):
            continue  # a malformed read-back judges nothing
        module = str(component.get("module", ""))
        if not any(module == root or module.startswith(root + ".") for root in module_roots):
            continue
        if component.get("kind") != "step":
            continue  # a process's update is a change over its interval: adding is how it is applied
        name = f"{module}.{component.get('name')}"
        if unjudged is None:
            try:
                judged = _accumulating_outputs(name, component, leaves_of)
            except TypesTooComplexError as e:
                unjudged = str(e)
            else:
                findings += judged
                continue
        findings.append(
            Finding(
                component=name,
                check="step-outputs-replace",
                severity="fail",
                detail=f"a step's results must replace, and its outputs could not be judged: {unjudged}",
            )
        )
    return findings


def _accumulating_outputs(name: str, component: dict[str, Any], leaves_of: _Leaves) -> list[Finding]:
    """A step's output ports that accumulate, one failure each; `TypesTooComplexError` once the budget is spent."""
    findings: list[Finding] = []
    for port, schema in (component.get("outputs") or {}).items():
        leaves = leaves_of.of(schema, str(port))
        if leaves:
            findings.append(
                Finding(
                    component=name,
                    check="step-outputs-replace",
                    severity="fail",
                    detail=f"a step's results must replace, but these accumulate when it fires again: "
                    f"{'; '.join(leaves)}. Declare them overwrite[...]",
                )
            )
    return findings


def import_findings(interfaces: dict[str, Any], module_roots: list[str], environment: str) -> list[Finding]:
    """What the read-back could not load: a module under ``module_roots`` that failed to import fails
    ``module-imports`` (every class under it is refused), and a solver of ``environment`` (registry/solvers.yaml)
    whose class the image does not provide fails ``solver-provided``. registry_env@6 lost ``six``, so
    ``pbsim_common.simulators`` did not import and every solver failed; both checks would have refused it at once."""
    from compose_api.registry.solvers import load_solvers

    findings: list[Finding] = []
    seen: set[str] = set()
    for failure in interfaces.get("errors") or []:
        module = str(failure.get("module", "")) if isinstance(failure, dict) else ""
        if module in seen or not any(module == root or module.startswith(root + ".") for root in module_roots):
            continue
        seen.add(module)
        detail = f"it does not import in the image: {failure.get('error', 'unknown error')}"
        findings.append(Finding(component=module, check="module-imports", severity="fail", detail=detail))
    provided = {f"{c.get('module')}.{c.get('name')}" for c in interfaces.get("components", []) if isinstance(c, dict)}
    for solver in load_solvers().solvers:
        target = solver.address.removeprefix("local:")
        if solver.environment != environment or target in provided:
            continue
        if any(target.startswith(module + ".") for module in seen):
            continue  # its module's failure says why
        detail = f"the solver {solver.id!r} (registry/solvers.yaml) runs this class, which the image does not provide"
        findings.append(Finding(component=target, check="solver-provided", severity="fail", detail=detail))
    return findings


# --- source checks ---------------------------------------------------------------------------------------------------

#: how much of a read-back's source findings is taken: the read-back is what the image said of itself
_MAX_SOURCE_FINDINGS = 2000


def source_findings(interfaces: dict[str, Any], module_roots: list[str]) -> list[Finding]:
    """What the source scan read back from the image (``registry/config_scan.py``, ``source_findings``) found under
    ``module_roots``. Each is a warning, which refuses nothing, while the scan is not enforced
    (``config_scan.ENFORCED``); enforced, a failure that refuses its component unless accepted (``accepted_findings``),
    and source that could not be scanned cannot be accepted."""
    severity: Literal["fail", "warn"] = "fail" if config_scan.ENFORCED else "warn"
    records = interfaces.get("source_findings")
    findings: list[Finding] = []
    for record in records[:_MAX_SOURCE_FINDINGS] if isinstance(records, list) else []:
        if not isinstance(record, dict) or record.get("check") not in config_scan.CHECKS:
            continue
        component = str(record.get("component", ""))[: config_scan.MAX_COMPONENT]
        if not any(component == root or component.startswith(root + ".") for root in module_roots):
            continue
        detail = f"its source: {str(record.get('detail', ''))[:1000]}"
        findings.append(Finding(component=component, check=str(record["check"]), severity=severity, detail=detail))
    return findings


# --- cases -----------------------------------------------------------------------------------------------------------


class Expectation(BaseModel):
    """One check of a case's results (the runner's ``.pber``: each emitter's rows). ``emitter`` names the emitter;
    ``field`` the emitted value, a ``numeric_result`` (time, columns, values) unless ``kind`` is ``rows``.

    - ``rows``: the emitter emitted at least ``min`` rows.
    - ``value``: ``column`` at ``time`` (the final row's result when omitted) is ``expected`` within the tolerance.
    - ``reference``: every column of ``reference`` (a CSV in the case, with a time column first) matches the result
      at the reference's times, within the tolerance.
    - ``scalar``: the emitted number ``field`` in row ``row`` (the last when omitted) is ``expected``, within the
      tolerance: for a component whose stores are plain numbers rather than a ``numeric_result``. ``field`` may be a
      dotted path into lists and maps, ``values.2.0`` (composition 7c-4: an ensemble's per-seed values).
    """

    kind: Literal["rows", "value", "reference", "scalar"]
    emitter: str
    field: str = "result"
    min: int = 1
    column: str | None = None
    time: float | None = None
    expected: float | None = None
    reference: str | None = None
    rel: float = 1e-6
    abs: float = 1e-9
    row: int = -1


class Case(BaseModel):
    """A compliance case: a document, the files it reads (by name, as the runner finds them in the archive), how long
    to run it, and what its results must show."""

    name: str = ""
    entry: str = ""
    description: str = ""
    document: str
    files: list[str] = Field(default_factory=list)
    interval: float = 1.0
    expect: list[Expectation] = Field(min_length=1)
    directory: Path | None = Field(default=None, exclude=True)

    def path(self, name: str) -> Path:
        if self.directory is None:
            raise ValueError(f"case {self.name} has no directory")
        return self.directory / name


def load_cases(entry: str, root: Path = COMPLIANCE_DIR) -> list[Case]:
    """An entry's cases, by name (``<root>/<entry>/<case>/case.yaml``); none for an entry that has none yet."""
    cases = []
    for case_file in sorted((root / entry).glob("*/case.yaml")):
        case = Case.model_validate(yaml.safe_load(case_file.read_text()))
        cases.append(
            case.model_copy(update={"name": case_file.parent.name, "entry": entry, "directory": case_file.parent})
        )
    return cases


@dataclass
class Outcome:
    """How one case went: passed, or each expectation it failed."""

    passed: bool
    failures: list[str] = field(default_factory=list)


def _close(actual: float, expected: float, rel: float, absolute: float) -> bool:
    return math.isclose(actual, expected, rel_tol=rel, abs_tol=absolute)


def _result(rows: list[Any], expectation: Expectation) -> dict[str, Any]:
    """The last row's numeric_result for the expectation's field (a step's result is replaced, so the last is it)."""
    for row in reversed(rows):
        value = row.get(expectation.field) if isinstance(row, dict) else None
        if isinstance(value, dict) and value.get("columns"):
            return value
    raise LookupError(f"emitter {expectation.emitter!r} emitted no {expectation.field!r} result")


def _at(result: dict[str, Any], column: str, time: float | None, tolerance: tuple[float, float]) -> float:
    columns = list(result["columns"])
    if column not in columns:
        raise LookupError(f"no column {column!r} (has {', '.join(columns[:12])})")
    times = [float(t) for t in result["time"]]
    row = len(times) - 1 if time is None else next((i for i, t in enumerate(times) if _close(t, time, *tolerance)), -1)
    if row < 0:
        raise LookupError(f"no time {time} in the result")
    return float(result["values"][row][columns.index(column)])


def _check(case: Case, expectation: Expectation, results: dict[str, Any]) -> list[str]:
    rows = results.get(expectation.emitter)
    if not isinstance(rows, list):
        return [f"emitter {expectation.emitter!r} emitted nothing"]
    if expectation.kind == "rows":
        return [] if len(rows) >= expectation.min else [f"{expectation.emitter}: {len(rows)} rows, < {expectation.min}"]
    if expectation.kind == "scalar":
        return _check_scalar(expectation, rows)
    try:
        result = _result(rows, expectation)
        if expectation.kind == "value":
            return _check_value(expectation, result)
        return _check_reference(case, expectation, result)
    except (LookupError, ValueError, IndexError, KeyError) as e:
        return [f"{expectation.emitter}: {e}"]


def _check_scalar(expectation: Expectation, rows: list[Any]) -> list[str]:
    where = f"{expectation.emitter}.{expectation.field} in row {expectation.row}"
    if expectation.expected is None:
        return ["a scalar expectation needs `expected`"]
    try:
        found: Any = rows[expectation.row]
        for step in expectation.field.split("."):
            found = found[int(step)] if isinstance(found, list) else found[step]
        actual = float(found)
    except (IndexError, KeyError, TypeError, ValueError) as e:
        return [f"{where}: no number ({type(e).__name__}: {e})"]
    if _close(actual, expectation.expected, expectation.rel, expectation.abs):
        return []
    return [f"{where}: {actual}, expected {expectation.expected}"]


def _check_value(expectation: Expectation, result: dict[str, Any]) -> list[str]:
    if expectation.column is None or expectation.expected is None:
        return ["a value expectation needs `column` and `expected`"]
    actual = _at(result, expectation.column, expectation.time, (1e-9, 1e-9))
    if _close(actual, expectation.expected, expectation.rel, expectation.abs):
        return []
    return [f"{expectation.column} at {expectation.time or 'the end'}: {actual}, expected {expectation.expected}"]


def _check_reference(case: Case, expectation: Expectation, result: dict[str, Any]) -> list[str]:
    if expectation.reference is None:
        return ["a reference expectation needs `reference`"]
    table = list(csv.reader(io.StringIO(case.path(expectation.reference).read_text())))
    header, body = table[0], [r for r in table[1:] if r]
    failures = []
    for record in body:
        time = float(record[0])
        for column, text in zip(header[1:], record[1:], strict=False):
            actual = _at(result, column.strip(), time, (1e-9, 1e-9))
            if not _close(actual, float(text), expectation.rel, expectation.abs):
                failures.append(f"{column.strip()} at {time}: {actual}, reference {text}")
    return failures[:20]


def evaluate(case: Case, results: dict[str, Any]) -> Outcome:
    """Check ``results`` (the run's ``.pber``, parsed) against every expectation of ``case``."""
    failures = [f for expectation in case.expect for f in _check(case, expectation, results)]
    return Outcome(passed=not failures, failures=failures)


def results_of(pber: str) -> dict[str, Any]:
    """A ``.pber`` file's results: each emitter's rows."""
    parsed = json.loads(pber)
    return parsed if isinstance(parsed, dict) else {}


_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def case_problems(case: Case) -> list[str]:
    """What keeps a case from running: a missing document or file, or a name the runner could not find by name."""
    problems = []
    for name in [case.document, *case.files, *(e.reference for e in case.expect if e.reference)]:
        if not _SAFE_NAME.match(name):
            problems.append(f"{case.entry}/{case.name}: {name!r} is not a plain file name")
        elif not case.path(name).is_file():
            problems.append(f"{case.entry}/{case.name}: {name} is missing")
    return problems
