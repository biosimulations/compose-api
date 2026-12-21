"""Compliance (docs/plan-environment-composition.md, step 5a): the generic check that a step's results replace, the
cases kept with an entry, and their evaluation against a run's results."""

import json
import math
from pathlib import Path
from typing import Any

import pytest

from compose_api.environments import compliance
from compose_api.environments.compliance import (
    Case,
    TypesTooComplexError,
    accumulating_leaves,
    evaluate,
    import_findings,
    load_cases,
    port_findings,
)

NUMERIC_RESULT = {"time": "list[float]", "columns": "list[string]", "values": "list[list[float]]"}
FIXED = {
    "time": "overwrite[list[float]]",
    "columns": "overwrite[list[string]]",
    "values": "overwrite[list[list[float]]]",
}


@pytest.mark.parametrize(
    ("schema", "leaves"),
    [
        ("float", ["p: float (adds)"]),
        ("overwrite[float]", []),
        ("map[float]", ["p[*]: float (adds)"]),
        ("map[overwrite[float]]", []),
        ("list[float]", ["p: list[float] (appends)"]),
        ("array", ["p: array (adds)"]),
        ("string", []),
        ("any", []),  # not judged
        ("unknown_name", []),  # not judged
        ("tuple[float,overwrite[float]]", ["p[0]: float (adds)"]),
        ({"a": "overwrite[float]", "b": "integer"}, ["p.b: integer (adds)"]),
        ({"_type": "overwrite[list[float]]"}, []),
    ],
)
def test_what_accumulates_is_found_where_it_does(schema: object, leaves: list[str]) -> None:
    assert accumulating_leaves(schema, {}, "p") == leaves


def test_named_types_are_resolved_and_a_cycle_ends() -> None:
    named = {"numeric_result": NUMERIC_RESULT, "results": "map[numeric_result]", "loop": "map[loop]"}
    assert accumulating_leaves("results", named, "r") == [
        "r[*].time: list[float] (appends)",
        "r[*].columns: list[string] (appends)",
        "r[*].values: list[list[float]] (appends)",
    ]
    assert accumulating_leaves("results", {**named, "numeric_result": FIXED}, "r") == []
    assert accumulating_leaves("loop", named, "l") == []


def _manifest() -> dict[str, object]:
    return {
        "components": [
            {"name": "UTC", "kind": "step", "module": "pkg.steps", "outputs": {"result": "numeric_result"}},
            {"name": "Ok", "kind": "step", "module": "pkg.steps", "outputs": {"data": "overwrite[map[float]]"}},
            {"name": "Ode", "kind": "process", "module": "pkg.procs", "outputs": {"x": "map[float]"}},  # deltas
            {"name": "Other", "kind": "step", "module": "elsewhere", "outputs": {"y": "float"}},  # another entry's
        ]
    }


def test_a_step_whose_results_accumulate_fails_and_a_process_does_not() -> None:
    (finding,) = port_findings(_manifest(), {"numeric_result": NUMERIC_RESULT}, ["pkg"])
    assert (finding.component, finding.check, finding.severity) == ("pkg.steps.UTC", "step-outputs-replace", "fail")
    assert "result.time: list[float] (appends)" in finding.detail and "overwrite[" in finding.detail
    assert port_findings(_manifest(), {"numeric_result": FIXED}, ["pkg"]) == []


def _nested(levels: int) -> str:
    return "map[" * levels + "float" + "]" * levels


def test_the_budget_holds_at_its_edges() -> None:
    """A builder's read-back is untrusted: a type is followed at most ``MAX_TYPE_DEPTH`` deep, and judging it costs at
    most ``MAX_TYPE_WORK`` (one per type visited, plus what each visit reads: here, the expression's characters)."""
    deepest = compliance.MAX_TYPE_DEPTH
    assert accumulating_leaves(_nested(deepest), {}, "p") == [f"p{'[*]' * deepest}: float (adds)"]
    with pytest.raises(TypesTooComplexError, match=r"^its port types are nested too deep to judge \(over 64 levels\)$"):
        accumulating_leaves(_nested(deepest + 1), {}, "p")
    longest = "x" * (compliance.MAX_TYPE_WORK - 1)  # with its visit, the whole budget (at a port with no name)
    assert accumulating_leaves(longest, {}, "") == []
    with pytest.raises(TypesTooComplexError, match=r"^its port types are too large to judge \(over 1000000 steps\)$"):
        accumulating_leaves(longest + "x", {}, "")


def test_a_dicts_keys_count_even_those_passed_over() -> None:
    """Each visit of a dict reads all its keys, those starting ``_`` (passed over, not judged) too: a type naming one
    with a million of them costs past the budget at once, however rarely it is visited."""
    passed_over = {f"_{i}": "float" for i in range(compliance.MAX_TYPE_WORK // 3)}  # each key at least 3 steps
    with pytest.raises(TypesTooComplexError, match="too large"):
        accumulating_leaves("T", {"T": passed_over}, "p")
    assert accumulating_leaves("T", {"T": dict(list(passed_over.items())[:1000])}, "p") == []


def test_the_path_to_each_type_counts() -> None:
    """A long name at the top is in the path, and so in the text of every leaf below it: each visit costs its path."""
    name = "k" * (compliance.MAX_TYPE_WORK * 6 // 10)
    with pytest.raises(TypesTooComplexError, match="too large"):
        accumulating_leaves({name: {"a": "float", "b": "float"}}, {}, "")
    assert accumulating_leaves({"k": {"a": "float"}}, {}, "") == ["k.a: float (adds)"]


def test_a_table_that_doubles_at_each_name_is_refused_and_a_small_one_is_judged() -> None:
    """Each name naming the next twice: the leaves of the first grow as 2**n. At 30 names (a few hundred bytes, 60
    levels deep: each name is two, the name and its tuple) it is refused for its size, within the depth judged; at 10,
    each of its 1024 leaves is found."""

    def doubling(names: int) -> dict[str, Any]:
        return {f"T{i}": f"tuple[T{i + 1},T{i + 1}]" for i in range(names)} | {f"T{names}": "float"}

    with pytest.raises(TypesTooComplexError, match="too large"):
        accumulating_leaves("T0", doubling(30), "p")
    leaves = accumulating_leaves("T0", doubling(10), "p")
    assert len(leaves) == 2**10 and set(leaves) == {
        f"p{''.join(f'[{i}]' for i in index)}: float (adds)"
        for index in ([(n >> (9 - k)) & 1 for k in range(10)] for n in range(2**10))
    }


def test_one_budget_covers_a_whole_read_back_and_what_it_cannot_judge_fails() -> None:
    """Steps whose ports each cost most of the budget are each judged alone. In one read-back the budget is shared:
    the steps judged before it ran out keep their findings, and the step it ran out on and every step after it fail,
    unjudged (closed, never open); processes are not judged either way."""
    costly = "x" * (compliance.MAX_TYPE_WORK * 6 // 10)

    def step(name: str, port: str) -> dict[str, Any]:
        return {"name": name, "kind": "step", "module": "pkg.steps", "outputs": {"out": port}}

    for alone in (step("C", costly), step("D", costly)):
        assert port_findings({"components": [alone]}, {}, ["pkg"]) == []
    process = {"name": "P", "kind": "process", "module": "pkg.procs", "outputs": {"x": "float"}}
    components = [step("A", "overwrite[float]"), step("B", "float"), step("C", costly), process, step("D", costly)]
    found = port_findings({"components": [*components, step("E", "overwrite[float]")]}, {}, ["pkg"])
    unjudged = "a step's results must replace, and its outputs could not be judged: its port types are too large"
    assert [(f.component, f.check, f.severity) for f in found] == [
        ("pkg.steps.B", "step-outputs-replace", "fail"),
        ("pkg.steps.D", "step-outputs-replace", "fail"),
        ("pkg.steps.E", "step-outputs-replace", "fail"),
    ]
    assert "accumulate" in found[0].detail and all(f.detail.startswith(unjudged) for f in found[1:])


def test_a_module_that_does_not_import_and_a_missing_solver_class_fail() -> None:
    """registry_env@6 (2026-11-06): python-dateutil 4 dropped six, tellurium imports it, and pbsim_common.simulators
    did not import, so no solver class was in the image."""
    six = "ModuleNotFoundError: No module named 'six'"
    broken = {
        "errors": [
            {"module": "pbsim_common.simulators", "error": six},
            {"module": "pbsim_common.simulators", "error": six},  # the describe script reports it once per root
            {"module": "elsewhere.plugin", "error": "ImportError: x"},  # not under the version's roots
        ],
        "components": [{"module": "pbsim_common.comparison", "name": "MSEComparison", "kind": "step"}],
    }
    (finding,) = import_findings(broken, ["pbsim_common"], "registry_env")
    assert (finding.component, finding.check, finding.severity) == ("pbsim_common.simulators", "module-imports", "fail")
    assert finding.detail == f"it does not import in the image: {six}"
    # no error recorded, yet the solvers' classes are missing: each solver says so
    missing = import_findings({"components": broken["components"]}, ["pbsim_common"], "registry_env")
    assert {(f.component.rsplit(".", 1)[1], f.check) for f in missing} == {
        ("CopasiUTCStep", "solver-provided"),
        ("TelluriumUTCStep", "solver-provided"),
        ("VCellUTCStep", "solver-provided"),
    }
    # registry_env@1's image provides them all; another environment's solvers are not its business
    manifest = json.loads((Path(__file__).parents[1] / "fixtures/resources/registry_env@1.interfaces.json").read_text())
    assert [
        f for f in import_findings(manifest, ["pbsim_common"], "registry_env") if f.check == "solver-provided"
    ] == []
    assert import_findings({"components": []}, ["pbsim_common"], "viva-pde-particle") == []


def test_registry_env_at_1_fails_exactly_the_steps_pbsim_common_21_fixes_and_its_tools() -> None:
    """registry_env@1's image (pbest's, before pbsim_common#21), as its committed manifest recorded it."""
    manifest = json.loads((Path(__file__).parents[1] / "fixtures/resources/registry_env@1.interfaces.json").read_text())
    roots = ["pbsim_common", "biosim_toolkit"]
    before = {f.component.rsplit(".", 1)[1] for f in port_findings(manifest, {"numeric_result": NUMERIC_RESULT}, roots)}
    after = {f.component.rsplit(".", 1)[1] for f in port_findings(manifest, {"numeric_result": FIXED}, roots)}
    assert {"CopasiUTCStep", "TelluriumUTCStep", "VCellUTCStep"} <= before - after
    assert after == {"ComparisonTool", "MSEComparison", "StatsTool", "SumOfSquaresTool"}  # still accumulating
    assert not {"DataGenerators", "Report", "Plots"} & before  # biosim-toolkit's steps already overwrite


def test_pbsim_commons_cases_are_complete() -> None:
    cases = load_cases("pbsim-common")
    assert {c.name for c in cases} >= {"copasi-phase-cycle", "tellurium-phase-cycle"}
    for case in cases:
        assert compliance.case_problems(case) == []
    assert load_cases("no-such-entry") == []


@pytest.mark.parametrize(
    ("entry", "case"),
    [
        ("viva-copasi", "phase-cycle-copasi-report"),
        ("viva-tellurium", "phase-cycle-copasi-report"),
        ("viva-tellurium", "stimulus-through-port"),
        ("viva-cobra", "textbook-fba-optimum"),
        ("viva-cobra", "textbook-dfba-process"),
        ("viva-maboss", "switching-analytic-oracle"),
        ("viva-nfsim", "flagella-seeded"),
        ("viva-smoldyn", "seeded-decay-2d"),
        ("viva-fenics", "poisson-quadratic-mms"),
        ("vivarium-tyssue", "sheet-relaxation"),
        ("viva-pde-particle", "region-mean-closed-form"),
        ("v2ecoli", "single-cell-growth"),
        ("viva-biogears", "hemorrhage-10s"),
        ("viva-cpm", "two-cell-volume-relaxation"),
        ("viva-munk", "field-decay-and-diffusion"),
        ("viva-grammar", "hill-response-by-hand"),
        ("viva-multicell-blueprint-sim", "munk-secretion-series"),
        ("viva-multicell-blueprint-sim", "cpm-blueprint-compiles-and-steps"),
        ("viva-multicell-blueprint-sim", "vertex-blueprint-compiles-and-steps"),
    ],
)
def test_onboarded_cases_load_and_their_files_exist(entry: str, case: str) -> None:
    """Each onboarded entry's case is found by name, and its document is present and self-contained."""
    (found,) = [c for c in load_cases(entry) if c.name == case]
    assert found.entry == entry
    assert compliance.case_problems(found) == []


BIOGEARS_RUN = Path(__file__).parents[1] / "fixtures" / "resources" / "viva-biogears-hemorrhage-10s.pber"

MULTICELL_RUNS = Path(__file__).parents[1] / "fixtures" / "resources" / "multicell"


@pytest.mark.parametrize(
    ("entry", "case"),
    [
        ("viva-grammar", "hill-response-by-hand"),
        ("viva-multicell-blueprint-sim", "munk-secretion-series"),
    ],
)
def test_analytic_multicell_cases_hold_their_run_and_fail_a_change(entry: str, case: str) -> None:
    """These two cases' expected values are worked by hand (the grammar's Hill equation; a geometric series of the
    field engine's scheme), not read from a run. Their results are a run through runner.py in the locked composed
    environment (process-bigraph 1.11.2, bigraph-schema 1.8.4, 2026-12-21; byte-identical twice): they pass. Each
    nonzero expected value raised by 1 % fails, and so does a run one row short, so the case discriminates."""
    (found,) = [c for c in load_cases(entry) if c.name == case]
    results = compliance.results_of((MULTICELL_RUNS / f"{entry}-{case}.pber").read_text())
    assert evaluate(found, results).passed
    checked = 0
    for index, expectation in enumerate(found.expect):
        if expectation.kind != "scalar" or not expectation.expected:
            continue
        changed = found.model_copy(deep=True)
        changed.expect[index].expected = expectation.expected * 1.01
        assert not evaluate(changed, results).passed, f"{expectation.field} row {expectation.row} is not checked"
        checked += 1
    assert checked
    assert not evaluate(found, {"emitter": results["emitter"][:1]}).passed


@pytest.mark.parametrize(
    ("field", "row", "value"),
    [
        ("time", -1, 9.0),
        ("blood_volume_mL", 0, 5532.36226926419 * 1.001),
        ("blood_volume_mL", -1, 5500.211823235651 * 1.001),
        ("total_blood_volume_lost_mL", -1, 32.17458403916558 * 1.001),
        ("total_blood_volume_lost_mL", -1, math.nan),
        ("heart_rate_bpm", -1, 72.37198929517879 * 1.001),
        ("mean_arterial_pressure_mmHg", -1, 95.79536313525229 * 1.001),
    ],
)
def test_viva_biogears_case_holds_its_cluster_run_and_fails_a_change(field: str, row: int, value: float) -> None:
    """The case's values are run 12958's (viva-biogears@1, byte-identical to 12959): its results pass. Each value moved
    by 0.1 % (ten times the tolerance), or made NaN, fails, and so does a run one row short."""
    (case,) = [c for c in load_cases("viva-biogears") if c.name == "hemorrhage-10s"]
    results = compliance.results_of(BIOGEARS_RUN.read_text())
    assert evaluate(case, results).passed
    changed = json.loads(json.dumps(results))
    changed["emitter"][row][field] = value
    assert not evaluate(case, changed).passed
    assert not evaluate(case, {"emitter": results["emitter"][:10]}).passed


V2ECOLI_RUN = Path(__file__).parents[1] / "fixtures" / "resources" / "v2ecoli-single-cell-growth-1ca0888b.pber"
V2ECOLI_PREVIOUS_RUN = Path(__file__).parents[1] / "fixtures" / "resources" / "v2ecoli-single-cell-growth-f5ef3b29.pber"
V2ECOLI_OWN_FIT_RUN = Path(__file__).parents[1] / "fixtures" / "resources" / "v2ecoli-single-cell-growth-a7b9a671.pber"
V2ECOLI_PIN_BEFORE_RUN = (
    Path(__file__).parents[1] / "fixtures" / "resources" / "v2ecoli-single-cell-growth-eb9901d4.pber"
)


def _v2ecoli_case() -> Case:
    (case,) = [c for c in load_cases("v2ecoli") if c.name == "single-cell-growth"]
    return case


def test_v2ecoli_case_holds_every_cell_the_service_has_produced_and_fails_one_that_does_not_grow() -> None:
    """The case's values are run 14318's (mash-f3ae3f0e91@11, v2ecoli 1ca0888b): its results pass, which shows only that
    they were transcribed, because that run is where they came from. What discriminates is the rest: run 14313 (@10,
    f5ef3b29, the cell the case held before, +7.5 % at row 30) and a researcher's own ParCa fit (a7b9a671, the
    flagella-cascade investigation, +7.0 % at row 30 and -0.23 % on length; a local run through runner.py on arm64
    macOS, where v2ecoli eb9901d4 gave run 14318's row 30 exactly) pass too, while a cell that does not grow fails and
    so does a run one row short. With the bands the case held until 2026-12-04 (5 % at row 30, 0.2 % on length) both
    of those cells failed it, and the fit's cell could not run in its own version."""
    case = _v2ecoli_case()
    results = compliance.results_of(V2ECOLI_RUN.read_text())
    assert evaluate(case, results).passed
    for other in (V2ECOLI_PREVIOUS_RUN, V2ECOLI_OWN_FIT_RUN):
        assert evaluate(case, compliance.results_of(other.read_text())).passed, other.name
    flat = json.loads(json.dumps(results))
    for row in flat["emitter"]:
        row["dry_mass_gain"] = 0.0
    assert not evaluate(case, flat).passed
    assert not evaluate(case, {"emitter": results["emitter"][:60]}).passed


def test_v2ecoli_pin_before_this_release_gave_the_cases_values_on_the_laptop_that_measured_the_fit() -> None:
    """The control for the test above: v2ecoli eb9901d4 (mash-f3ae3f0e91@13, the pin until 2026-12-04), run through
    runner.py on the arm64 macOS laptop that measured a7b9a671, gives the case's row 30 exactly (the case's values are
    cluster run 14318's) and its final gain and length to within 3e-7 and 2e-9. That is why the +7.0 % of the fit's cell
    there is put down to the fit; that it holds on the cluster is not shown."""
    rows = compliance.results_of(V2ECOLI_PIN_BEFORE_RUN.read_text())["emitter"]
    assert rows[30]["dry_mass_gain"] == pytest.approx(1.8645209954510165, rel=1e-12)
    assert rows[-1]["dry_mass_gain"] == pytest.approx(3.9822930135759407, rel=3e-7)
    assert rows[-1]["length"] == pytest.approx(1.8131819399536837, rel=2e-9)


@pytest.mark.parametrize(
    ("field", "row", "value"),
    [
        ("global_time", -1, 59.0),
        ("dry_mass_gain", 30, 1.8645209954510165 * 1.25),
        ("dry_mass_gain", 30, math.nan),
        ("dry_mass_gain", -1, 3.9822930135759407 * 0.90),
        ("length", -1, 1.8131819399536837 * 1.01),
    ],
)
def test_v2ecoli_case_fails_a_value_moved_past_its_band(field: str, row: int, value: float) -> None:
    """Each asserted value moved well past its band (25 % at row 30, 10 % on the final gain, 1 % on length, which is
    twice its band), or made NaN, or the clock stopped early, fails the case."""
    results = compliance.results_of(V2ECOLI_RUN.read_text())
    results["emitter"][row][field] = value
    assert not evaluate(_v2ecoli_case(), results).passed


def _result(scale: float = 1.0) -> dict[str, object]:
    return {
        "emitter": [
            {"result": {"time": [0.0, 1.0, 2.0], "columns": ["A", "B"], "values": [[0, 5], [1, 6], [2 * scale, 7]]}}
        ]
    }


def _case(tmp_path: Path, *expect: dict[str, object]) -> Case:
    (tmp_path / "reference.csv").write_text("time,A,B\n0,0,5\n2,2,7\n")
    return Case.model_validate({"document": "d.pbg", "expect": list(expect), "directory": tmp_path, "name": "c"})


def test_a_case_passes_or_says_what_failed(tmp_path: Path) -> None:
    case = _case(
        tmp_path,
        {"kind": "rows", "emitter": "emitter", "min": 1},
        {"kind": "value", "emitter": "emitter", "column": "A", "expected": 2.0, "rel": 1e-9},
        {"kind": "value", "emitter": "emitter", "column": "B", "time": 1.0, "expected": 6.0},
        {"kind": "reference", "emitter": "emitter", "reference": "reference.csv", "rel": 1e-9},
    )
    assert evaluate(case, _result()).passed
    off = evaluate(case, _result(scale=1.5))
    assert not off.passed
    assert off.failures == ["A at the end: 3.0, expected 2.0", "A at 2.0: 3.0, reference 2"]
    nothing = evaluate(case, {})
    assert not nothing.passed and nothing.failures[0] == "emitter 'emitter' emitted nothing"
    missing = evaluate(
        _case(tmp_path, {"kind": "value", "emitter": "emitter", "column": "Z", "expected": 1}), _result()
    )
    assert "no column 'Z'" in missing.failures[0]


def test_a_case_names_plain_files_that_exist(tmp_path: Path) -> None:
    case = _case(tmp_path, {"kind": "rows", "emitter": "emitter"}).model_copy(
        update={"files": ["../escape.sbml", "absent.sbml"], "entry": "e"}
    )
    problems = compliance.case_problems(case)
    assert "e/c: '../escape.sbml' is not a plain file name" in problems
    assert "e/c: d.pbg is missing" in problems and "e/c: absent.sbml is missing" in problems


def test_viva_basic_processes_case_checks_plain_numbers() -> None:
    """Its stores are floats, not a numeric_result: `scalar` expectations, here against the rows compose-api's runner
    emitted for this document on 2026-10-26 (x: 1 + 2 per step; y = 3x + 1; one tick per step)."""
    (case,) = [c for c in load_cases("viva-basic-processes") if c.name == "intervention-and-expression"]
    assert compliance.case_problems(case) == []
    rows = [{"x": 1.0 + 2 * t, "y": 3 * (1.0 + 2 * t) + 1, "tick": t, "global_time": float(t)} for t in range(6)]
    assert evaluate(case, {"emitter": rows}).passed
    wrong = [*rows[:-1], {**rows[-1], "y": 33.0}]
    outcome = evaluate(case, {"emitter": wrong})
    assert not outcome.passed and outcome.failures == ["emitter.y in row -1: 33.0, expected 34.0"]
    missing = evaluate(case, {"emitter": [{"x": 1.0}]})
    assert any("no number" in f for f in missing.failures)


def test_viva_basic_processes_time_series_case_checks_the_hold() -> None:
    """TimeSeriesStep replays samples at t = 0, 30, 60, 90 with a zero-order hold, and a Step reads each at its instant
    (y = 2c); after the last sample the last value holds. Rows by hand."""
    (case,) = [c for c in load_cases("viva-basic-processes") if c.name == "time-series-replay"]
    assert compliance.case_problems(case) == []
    held = [0.0, 2.5, 1.5, 0.5, 0.5, 0.5]
    rows = [{"t": 30.0 * k, "c": c, "y": 2 * c, "global_time": 30.0 * k} for k, c in enumerate(held)]
    assert evaluate(case, {"emitter": rows}).passed
    late = [{**row, "c": held[max(k - 1, 0)], "y": 2 * held[max(k - 1, 0)]} for k, row in enumerate(rows)]
    assert not evaluate(case, {"emitter": late}).passed  # one interval late: the hold read before the sample


def test_viva_pde_particles_case_reads_an_ensembles_values_by_path() -> None:
    """Its emitter records each seed's values as lists, so `scalar` reads `values.2.0`: a path into lists and maps
    (composition 7c-4). The rows are what compose-api's runner emitted for this document in the registry_env@5 +
    viva-pde-particle environment on 2026-10-27, identical to its prebuilt image's."""
    (case,) = [c for c in load_cases("viva-pde-particle") if c.name == "fokker-planck-ensemble"]
    assert compliance.case_problems(case) == []
    values = [[0.07137369415367853, 0.0004004746655585104], [0.0, 0.0],
              [0.09234150979599469, 0.0020975747341526988], [0.0, 0.0]]  # fmt: skip
    rows = [{"seeds": [], "values": []}, {"seeds": [1, 2, 3, 4], "values": values}]
    assert evaluate(case, {"emitter": rows}).passed
    off = [rows[0], {"seeds": [1, 2, 3, 4], "values": [values[0], values[1], [0.09, 0.002], values[3]]}]
    outcome = evaluate(case, {"emitter": off})
    assert not outcome.passed and any(f.startswith("emitter.values.2.0 in row -1: 0.09") for f in outcome.failures)
    short = evaluate(case, {"emitter": [rows[0], {"seeds": [1], "values": [values[0]]}]})
    assert any("no number (IndexError" in f for f in short.failures)
    # the document names its emitter fully qualified (D7c.2), never viva-pde-particle's own short `ram-emitter`
    document = json.loads(case.path(case.document).read_text())
    assert document["state"]["emitter"]["address"] == "local:process_bigraph.emitter.RAMEmitter"


def test_viva_pde_particles_region_mean_case_holds_its_closed_forms() -> None:
    """RegionMean (viva-pde-particle#70) over FVReactionDiffusion's fields. The rows are what compose-api's runner
    emitted for this document on 2026-11-18, on process-bigraph 1.9.1 with viva-pde-particle at 25e8a05. Each wrong
    reduction fails, so the case tells them apart:
    - a node of 7 uM inside the mask: 57/26;
    - the mask transposed: 5.2, which the non-square grid exposes;
    - a plain node average: 876/143;
    - the exact exponential in place of the scheme's explicit Euler: 0.5 e^-0.1."""
    (case,) = [c for c in load_cases("viva-pde-particle") if c.name == "region-mean-closed-form"]
    assert compliance.case_problems(case) == []
    whole = 715 / 120
    rows: list[dict[str, Any]] = [
        {"inner": {"B": 2.0, "A": 0.5}, "whole": {"B": whole}, "global_time": 0.0},
        {"inner": {"B": 2.0, "A": 0.4523960735568535}, "whole": {"B": whole}, "global_time": 1.0},
        {"inner": {"B": 2.0, "A": 0.40932441473931513}, "whole": {"B": whole}, "global_time": 2.0},
    ]
    assert evaluate(case, {"emitter": rows}).passed

    def failures(field: str, value: float) -> list[str]:
        store, species = field.split(".")
        bad = [rows[0], *({**r, store: {**r[store], species: value}} for r in rows[1:])]
        return evaluate(case, {"emitter": bad}).failures

    assert any(f.startswith("emitter.inner.B in row 1: 2.19") for f in failures("inner.B", 57 / 26))
    assert any(f.startswith("emitter.inner.B in row 1: 5.2") for f in failures("inner.B", 5.2))
    assert any(f.startswith("emitter.whole.B in row 2: 6.12") for f in failures("whole.B", 876 / 143))
    assert any(f.startswith("emitter.inner.A in row 1: 0.45241") for f in failures("inner.A", 0.5 * math.exp(-0.1)))
    document = json.loads(case.path(case.document).read_text())
    addresses = {node["address"] for node in document["state"].values() if isinstance(node, dict) and "address" in node}
    assert addresses == {
        "local:viva_pde_particle.processes.fv_reaction_diffusion.FVReactionDiffusion",
        "local:viva_pde_particle.steps.transfer.RegionMean",
        "local:process_bigraph.emitter.RAMEmitter",
    }


def test_an_accepted_failure_stays_on_the_record_and_refuses_nothing() -> None:
    """A failure a recorded acceptance names is marked with its reason and no longer refuses the component; another
    check's failure, or the same check on another component, still does."""
    from compose_api.environments.compliance import Finding, accept, refused, refuses

    accepted = [{"component": "pkg.Gated", "check": "step-outputs-replace", "reason": "gated",
                 "evidence": "tests/test_gate.py"}]  # fmt: skip
    findings = [
        Finding(component="pkg.Gated", check="step-outputs-replace", severity="fail", detail="adds"),
        Finding(component="pkg.Gated", check="module-imports", severity="fail", detail="no module"),
        Finding(component="pkg.Other", check="step-outputs-replace", severity="fail", detail="adds"),
    ]
    marked = [f.model_dump() for f in accept(findings, accepted)]
    assert [f["accepted"] for f in marked] == ["gated", None, None]
    assert [refuses(f) for f in marked] == [False, True, True]
    assert refused(marked) == {"pkg.Gated": "no module", "pkg.Other": "adds"}  # admission's and the report's


@pytest.mark.asyncio
async def test_only_a_composed_version_accepts_and_only_what_it_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading back a version's image stores its findings with the acceptances that version recorded when it was made
    (and its lock checked), never the manifest's now: a prebuilt or shared version, recording none, accepts none."""
    from compose_api.environments import contents, pixi
    from compose_api.simulation.models import EnvironmentVersion, VersionState

    stored: list[list[dict[str, Any]]] = []

    class Versions:
        async def set_contents(self, *args: object) -> None:
            pass

        async def set_findings(self, version_id: int, findings: list[dict[str, Any]]) -> None:
            stored.append(findings)

    class Database:
        def get_environments_db(self) -> Versions:
            return Versions()

    entry = {"id": "pkg", "install": {"git": "https://github.com/o/pkg", "commit": "a" * 40},
             "accepted": [{"component": "pkg.steps.UTC", "check": "step-outputs-replace", "reason": "gated",
                           "evidence": "tests/test_gate.py"}]}  # fmt: skip
    monkeypatch.setattr(contents, "version_roots", lambda version: ["pkg"])  # the roots its entries provide
    files = {"interfaces.json": json.dumps(_manifest()), "types.json": json.dumps({"numeric_result": NUMERIC_RESULT})}
    for contract, expected in ((pixi.RUNTIME_CONTRACT, "gated"), (1, None)):
        version = EnvironmentVersion(
            database_id=1, environment_id=1, environment="mash-pkg", number=1, state=VersionState.READY,
            simulator_id=1, spec={"entries": [entry]}, runtime_contract=contract,
        )  # fmt: skip
        await contents._store(Database(), version, files)  # type: ignore[arg-type]
        (utc,) = [f for f in stored[-1] if f["component"] == "pkg.steps.UTC"]
        assert (utc["severity"], utc["accepted"]) == ("fail", expected)


@pytest.mark.asyncio
async def test_a_read_back_too_complex_to_judge_is_stored_with_its_steps_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the cluster too, a read-back whose port types cannot be judged is stored, its contents and its findings, with
    each step it could not judge refused: admission refuses them (fail closed), and the version is read back."""
    from compose_api.environments import contents
    from compose_api.simulation.models import EnvironmentVersion, VersionState

    stored: list[Any] = []

    class Versions:
        async def set_contents(self, version_id: int, installed: str | None, interfaces: object) -> None:
            stored.append(("contents", installed))

        async def set_findings(self, version_id: int, findings: list[dict[str, Any]]) -> None:
            stored.append(("findings", [(f["component"], f["severity"], f["detail"][:56]) for f in findings]))

    class Database:
        def get_environments_db(self) -> Versions:
            return Versions()

    monkeypatch.setattr(contents, "version_roots", lambda version: ["pkg"])
    step = {"name": "UTC", "kind": "step", "module": "pkg.steps", "outputs": {"result": _nested(65)}}
    version = EnvironmentVersion(
        database_id=1, environment_id=1, environment="mash-pkg", number=1, state=VersionState.READY, simulator_id=1,
        spec={"entries": []},
    )  # fmt: skip
    files = {"interfaces.json": json.dumps({"components": [step]}), "installed.txt": "pkg==1\n"}
    await contents._store(Database(), version, files)  # type: ignore[arg-type]
    assert stored == [
        ("contents", "pkg==1\n"),
        ("findings", [("pkg.steps.UTC", "fail", "a step's results must replace, and its outputs could not")]),
    ]
