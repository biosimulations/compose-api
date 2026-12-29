"""A static scan of a registry entry's source for calls that run, import or load whatever they are given.

``registry/validation.py`` judges a document's addresses. What a component does with its own config is in its source,
so this reads the source under an entry's ``module_roots`` and reports:

- ``config-driven-exec``: an import, attribute lookup, evaluation (``eval``, a ``.eval(...)`` method such as a
  DataFrame's, ``sympy``'s ``sympify``, ``parse_expr`` and ``lambdify``) or process launch whose argument comes from
  config (``config``, ``self.parameters``), a parameter, or something fetched at run time;
- ``unsafe-deserialization``: a load that can run code from the file it reads (``pickle``, ``dill``, ``joblib``,
  ``jsonpickle``, ``torch.load`` without ``weights_only=True``, ``yaml`` without a safe loader, ``numpy.load`` with
  ``allow_pickle``), whatever its argument;
- ``source-unscannable``: a root or a module that cannot be read as Python source, a symbolic link (not followed), or
  a root whose scan took longer than ``BUDGET_SECONDS``. It is never counted as clean.

It runs in two places: inside a composed image when it is read back (``build_k8s.readings_script``, which runs this
file as a script, so it imports the standard library only), and on a pull request that changes ``manifest.yaml``
(``registry/source_check.py``). Its findings are reported only (``ENFORCED``): they are recorded on the version and
printed by the CI job, and refuse and fail nothing. Enforced, a finding refuses its class (or module) unless the
entry records an accepted finding for it (``accepted_findings``, as for ``step-outputs-replace``).

It over-reports on purpose. Every parameter counts as a source, and a name stays tainted for its whole scope. A class
or function that uses a flagged one is reported too. It does not follow a value into another function's body except
through that rule, and it does not see native extensions, or calls reached by names computed at run time (for
example ``globals()[name]``).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import signal
import sys
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

#: whether findings refuse the component they name and fail the manifest check; False records and prints them only.
#: A version keeps the severity it was read back with, until it is read back again.
ENFORCED = False

#: the longest one root's scan may take before it is recorded as unscanned, when a call gives few roots; scaled down
#: when it gives many (``TOTAL_BUDGET_SECONDS``), well inside the time of the job that reads an image back, whose
#: other readings a scan must not cost
BUDGET_SECONDS = 120

#: the longest ``records_of`` may take in total, however many roots it is given: an environment's module roots are
#: all given in one call (``build_k8s.py``), so a slow root does not grow the call's time without bound
TOTAL_BUDGET_SECONDS = 600

CONFIG_EXEC = "config-driven-exec"
UNSAFE_LOAD = "unsafe-deserialization"
UNSCANNABLE = "source-unscannable"
CHECKS = (CONFIG_EXEC, UNSAFE_LOAD, UNSCANNABLE)

#: calls whose every argument says what runs
_EXEC_SINKS = frozenset({
    "importlib.import_module",
    "importlib.__import__",
    "importlib.util.spec_from_file_location",
    "importlib.machinery.SourceFileLoader",
    "import_module",
    "__import__",
    "eval",
    "exec",
    "pydoc.locate",
    "pkgutil.resolve_name",
    "runpy.run_path",
    "runpy.run_module",
    "operator.attrgetter",
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
    "subprocess.Popen",
    "subprocess.getoutput",
    "subprocess.getstatusoutput",
    "os.system",
    "os.popen",
    "os.posix_spawn",
    "asyncio.create_subprocess_exec",
    "asyncio.create_subprocess_shell",
    # sympy evaluates the strings these are given
    "sympy.S",
    "sympy.sympify",
    "sympy.core.sympify.sympify",
    "sympy.parse_expr",
    "sympy.parsing.sympy_parser.parse_expr",
    "sympy.lambdify",
    "sympy.utilities.lambdify.lambdify",
})
_EXEC_PREFIXES = ("os.exec", "os.spawn")
#: calls where one positional argument names what is reached
_EXEC_ARGUMENT = {"getattr": 1, "operator.methodcaller": 0}

_LOADS = frozenset({
    "pickle.load",
    "pickle.loads",
    "pickle.Unpickler",
    "_pickle.load",
    "_pickle.loads",
    "_pickle.Unpickler",
    "dill.load",
    "dill.loads",
    "dill.Unpickler",
    "cloudpickle.load",
    "cloudpickle.loads",
    "joblib.load",
    "jsonpickle.decode",
    "jsonpickle.loads",
    "jsonpickle.unpickler.decode",
    "pandas.read_pickle",
    "shelve.open",
    "yaml.unsafe_load",
    "yaml.unsafe_load_all",
    "yaml.full_load",
    "yaml.full_load_all",
})
#: loads that are safe or not by their arguments
_CONDITIONAL_LOADS = frozenset({"yaml.load", "yaml.load_all", "numpy.load", "torch.load"})
_SAFE_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"})

#: calls whose result was fetched this run, from outside the entry's own code
_FETCH_CALLS = frozenset({
    "requests.get",
    "requests.post",
    "requests.request",
    "urllib.request.urlopen",
    "urlopen",
    "httpx.get",
    "httpx.post",
    "httpx.request",
})

#: methods that put their arguments into the object they are called on
_FILLS = frozenset({"append", "extend", "insert", "add", "update", "setdefault", "__setitem__"})


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    sink: str
    detail: str
    check: str = CONFIG_EXEC
    module: str = ""
    #: the top-level class, function or assigned name it is in; empty for other module-level code
    scope: str = ""

    @property
    def component(self) -> str:
        """What is refused for it: the class (or function, which may be a step) it is in; for module-level code, the
        whole module."""
        return f"{self.module}.{self.scope}" if self.scope else self.module

    def __str__(self) -> str:
        if self.check == UNSCANNABLE:
            return f"{self.file}: {self.detail}"
        if self.sink == "uses":
            return f"{self.file}:{self.line}: uses {self.detail}"
        return f"{self.file}:{self.line}: {self.sink} called with {self.detail}"


def _is_sink(name: str) -> bool:
    return name in _EXEC_SINKS or name in _EXEC_ARGUMENT or name.startswith(_EXEC_PREFIXES)


def _dotted(node: ast.expr) -> str | None:
    """The dotted name a ``Name``/``Attribute`` chain spells, or None for anything else."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _literal(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


@dataclass
class _Module:
    name: str
    file: str
    package: bool
    tree: ast.Module
    #: a local name (or dotted target) -> what it is, by import or assignment
    aliases: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                self._imported(node)
            elif isinstance(node, ast.ImportFrom):
                self._imported_from(node)
        for statement in self.tree.body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.aliases.setdefault(statement.name, f"{self.name}.{statement.name}")
        self._assigned()

    def _imported(self, node: ast.Import) -> None:
        for alias in node.names:
            top = alias.name.partition(".")[0]
            self.aliases[alias.asname or top] = alias.name if alias.asname else top

    def _imported_from(self, node: ast.ImportFrom) -> None:
        base = node.module or ""
        if node.level:
            parts = self.name.split(".")
            if not self.package:
                parts = parts[:-1]
            parts = parts[: max(len(parts) - node.level + 1, 0)]
            base = ".".join(parts + ([node.module] if node.module else []))
        for alias in node.names:
            if alias.name != "*":
                self.aliases[alias.asname or alias.name] = f"{base}.{alias.name}".lstrip(".")

    def _assigned(self) -> None:
        for node in ast.walk(self.tree):  # `run = subprocess.run`, once every import is known
            if isinstance(node, ast.Assign):
                resolved = self.resolve(node.value)
                if resolved and (_is_sink(resolved) or resolved in _LOADS | _CONDITIONAL_LOADS):
                    for target in node.targets:
                        if (name := _dotted(target)) is not None:
                            self.aliases[name] = resolved

    def resolve(self, node: ast.expr) -> str | None:
        """What an expression names, through imports, assigned aliases and ``getattr`` with a literal name."""
        name: str | None = None
        if isinstance(node, ast.Name):
            name = self.aliases.get(node.id, node.id)
        elif isinstance(node, ast.Attribute):
            whole = _dotted(node)
            if whole is not None and whole in self.aliases:
                name = self.aliases[whole]
            else:
                base = self.resolve(node.value)
                name = None if base is None else f"{base}.{node.attr}"
        elif isinstance(node, ast.Call) and node.args:
            func = self.resolve(node.func)
            if func == "getattr" and len(node.args) > 1:
                base, attr = self.resolve(node.args[0]), _literal(node.args[1])
                name = None if base is None or attr is None else f"{base}.{attr}"
            elif func in ("importlib.import_module", "__import__"):
                name = _literal(node.args[0])
        if name is None:
            return None
        return name.removeprefix("builtins.").removeprefix("__builtins__.")


def _scope_nodes(statements: Sequence[ast.AST]) -> tuple[list[ast.AST], list[ast.AST]]:
    """Every node of one scope, and the functions and classes defined in it (their decorators and defaults belong to
    this scope, their bodies to their own)."""
    nodes: list[ast.AST] = []
    definitions: list[ast.AST] = []
    pending: list[ast.AST] = list(statements)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.ClassDef):
            definitions.append(node)
            pending.extend([*node.decorator_list, *node.bases, *(k.value for k in node.keywords)])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.append(node)
            defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            pending.extend([*node.decorator_list, *defaults])
        else:
            nodes.append(node)
            pending.extend(ast.iter_child_nodes(node))
    nodes.sort(key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
    definitions.sort(key=lambda n: getattr(n, "lineno", 0))
    return nodes, definitions


def _parameters(arguments: ast.arguments) -> set[str]:
    every = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    return {a.arg for a in every if a is not None} - {"self", "cls"}


def _mark(target: ast.expr, tainted: set[str]) -> None:
    if isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            _mark(element, tainted)
    elif isinstance(target, (ast.Starred, ast.Subscript)):
        _mark(target.value, tainted)
    elif (name := _dotted(target)) is not None and name != "self":
        tainted.add(name)


def _flows(node: ast.AST) -> Iterator[tuple[ast.expr, ast.expr]]:
    """(source, target) for each way this node moves a value into a name."""
    if isinstance(node, ast.Assign):
        yield from ((node.value, target) for target in node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
        yield node.value, node.target
    elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
        yield node.iter, node.target
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        yield node.context_expr, node.optional_vars
    elif isinstance(node, ast.Call):
        yield from _filled(node)
    elif type(node).__name__ == "Match":
        yield from _matched(node)


def _filled(node: ast.Call) -> Iterator[tuple[ast.expr, ast.expr]]:
    if isinstance(node.func, ast.Attribute) and node.func.attr in _FILLS:
        for argument in [*node.args, *(k.value for k in node.keywords)]:
            yield argument, node.func.value


def _matched(node: ast.AST) -> Iterator[tuple[ast.expr, ast.expr]]:
    """The names a ``match`` statement binds from its subject."""
    for case in getattr(node, "cases", []):
        for part in ast.walk(case.pattern):
            for name in (getattr(part, "name", None), getattr(part, "rest", None)):
                if name:
                    yield getattr(node, "subject"), ast.Name(id=name)  # noqa: B009


class _Scanner:
    def __init__(self, module: _Module) -> None:
        self.module = module
        self.findings: list[Finding] = []

    def reason(self, node: ast.expr, tainted: set[str]) -> str | None:
        """Why this expression is not the entry's own constant, if any part of it is not."""
        parts = list(ast.walk(node))
        for part in parts:
            if isinstance(part, ast.Call) and (name := self.module.resolve(part.func)) in _FETCH_CALLS:
                return f"the result of {name}(...), fetched at run time"
        for part in parts:
            if isinstance(part, ast.Name):
                if part.id == "config":
                    return "a config value"
                if part.id in tainted:
                    return f"{part.id!r}, a tainted name"
            elif isinstance(part, ast.Attribute):
                # ``self.parameters`` is config where a base class sets it, which this class's source does not show
                if part.attr == "config" or _dotted(part) == "self.parameters":
                    return "a config value"
                if (whole := _dotted(part)) in tainted:
                    return f"{whole!r}, a tainted name"
        return None

    def taint(self, nodes: list[ast.AST], sources: set[str]) -> set[str]:
        tainted = set(sources)
        for node in nodes:
            if isinstance(node, ast.Lambda):
                tainted |= _parameters(node.args)
        flows = [flow for node in nodes for flow in _flows(node)]
        while True:
            before = len(tainted)
            for source, target in flows:
                if self.reason(source, tainted):
                    _mark(target, tainted)
            if len(tainted) == before:
                return tainted

    def _loads_code(self, name: str, call: ast.Call) -> bool:
        """Whether this call can run code from what it reads."""
        if name in _LOADS:
            return True
        if name not in _CONDITIONAL_LOADS:
            return False
        keywords = {k.arg: k.value for k in call.keywords}
        if name.startswith("yaml."):
            loader = keywords.get("Loader") or (call.args[1] if len(call.args) > 1 else None)
            resolved = None if loader is None else self.module.resolve(loader)
            return resolved is None or resolved.rpartition(".")[2] not in _SAFE_YAML_LOADERS
        if name == "torch.load":
            value = keywords.get("weights_only")
            return not (isinstance(value, ast.Constant) and value.value is True)
        allow = keywords.get("allow_pickle") or (call.args[2] if len(call.args) > 2 else None)
        if allow is None:
            return None in keywords  # **kwargs may carry it
        return not (isinstance(allow, ast.Constant) and not allow.value)

    def _handed_sink(self, call: ast.Call) -> tuple[str, list[ast.expr]] | None:
        """A sink passed to another call to be called there (``map(eval, names)``, ``partial(import_module, name)``),
        with that call's other arguments."""
        every = [*call.args, *(k.value for k in call.keywords)]
        for argument in every:
            if isinstance(argument, (ast.Name, ast.Attribute)):
                name = self.module.resolve(argument)
                if name is not None and name != "getattr" and _is_sink(name):
                    return name, [other for other in every if other is not argument]
        return None

    def _runs(self, name: str, call: ast.Call) -> tuple[str, Sequence[ast.expr]] | None:
        """(sink, the arguments that say what it runs) for a call that reaches a sink."""
        if name in _EXEC_ARGUMENT:
            index = _EXEC_ARGUMENT[name]
            if any(isinstance(a, ast.Starred) for a in call.args[: index + 1]):
                return name, call.args
            return name, call.args[index : index + 1]
        if _is_sink(name):
            return name, [*call.args, *(k.value for k in call.keywords)]
        if name.endswith(".eval"):  # DataFrame.eval, pandas.eval: the first argument is the expression
            return name, [*call.args[:1], *(k.value for k in call.keywords if k.arg == "expr")]
        return self._handed_sink(call)

    def calls(self, nodes: list[ast.AST], tainted: set[str], scope: str) -> None:
        def found(line: int, sink: str, detail: str, check: str) -> None:
            finding = Finding(self.module.file, line, sink, detail, check, self.module.name, scope)
            self.findings.append(finding)

        for node in nodes:
            if not isinstance(node, ast.Call) or (name := self.module.resolve(node.func)) is None:
                continue
            if self._loads_code(name, node):
                found(node.lineno, name, "a file that may run code as it is loaded", UNSAFE_LOAD)
            elif reached := self._runs(name, node):
                sink, arguments = reached
                if why := next(filter(None, (self.reason(a, tainted) for a in arguments)), None):
                    found(node.lineno, sink, why, CONFIG_EXEC)

    def scope(self, statements: Sequence[ast.AST], sources: set[str], scope: str = "") -> None:
        """Scan one scope and everything defined in it."""
        nodes, definitions = _scope_nodes(statements)
        tainted = self.taint(nodes, sources)
        self.calls(nodes, tainted, scope)
        for definition in definitions:
            top = scope or str(getattr(definition, "name", ""))
            if isinstance(definition, ast.ClassDef):
                self._class(definition, tainted, top)
            elif isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.scope(definition.body, tainted | _parameters(definition.args), top)

    def _class(self, node: ast.ClassDef, inherited: set[str], scope: str) -> None:
        """A class: an attribute one method fills from a source is a source in every method."""
        attributes: set[str] = set()
        methods = [m for m in _scope_nodes(node.body)[1] if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        while True:
            before = len(attributes)
            for method in methods:
                sources = inherited | attributes | _parameters(method.args)
                local = self.taint(_scope_nodes(method.body)[0], sources)
                attributes |= {name for name in local if name.startswith(("self.", "cls."))}
            if len(attributes) == before:
                break
        self.scope(node.body, inherited | attributes, scope)


def _follow(modules: dict[str, _Module], name: str) -> str:
    """``name`` through re-exports: ``package.helper`` imported into a package from one of its modules."""
    for _ in range(8):
        parts = name.split(".")
        for i in range(len(parts) - 1, 0, -1):
            module = modules.get(".".join(parts[:i]))
            if module is None:
                continue
            target = module.aliases.get(parts[i])
            if target is None or target == ".".join(parts[: i + 1]):
                return name
            name = ".".join([target, *parts[i + 1 :]])
            break
        else:
            return name
    return name


def _named(statement: ast.stmt) -> str:
    """The name a top-level statement defines, or "" when it defines none."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return statement.name
    if isinstance(statement, (ast.Assign, ast.AnnAssign)):
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        if isinstance(targets[0], ast.Name):
            return targets[0].id
    return ""


def _references(modules: dict[str, _Module]) -> Iterator[tuple[_Module, str, int, str]]:
    """(module, defined name, line, name referred to) for each top-level statement that defines a name."""
    for module in modules.values():
        for statement in module.tree.body:
            if not (scope := _named(statement)):
                continue
            seen: set[str] = set()
            for node in ast.walk(statement):
                if isinstance(node, (ast.Name, ast.Attribute)) and (name := module.resolve(node)) is not None:
                    name = _follow(modules, name)
                    if name not in seen:
                        seen.add(name)
                        yield module, scope, node.lineno, name


def _users(modules: dict[str, _Module], findings: list[Finding]) -> list[Finding]:
    """A finding for every top-level class, function or name that uses a flagged one, until no more are found."""
    for module in modules.values():  # so a module's own names resolve the way another module's import of them does
        for statement in module.tree.body:
            if name := _named(statement):
                module.aliases.setdefault(name, f"{module.name}.{name}")
    # who refers to each name, or to something under it
    referring: dict[str, list[tuple[_Module, str, int]]] = {}
    for module, scope, line, name in _references(modules):
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            referring.setdefault(".".join(parts[:i]), []).append((module, scope, line))
    known = {(f.module, f.scope, f.check) for f in findings}
    pending = deque(sorted({(f.component, f.check) for f in findings if f.scope}))
    added: list[Finding] = []
    while pending:
        target, check = pending.popleft()
        for module, scope, line in referring.get(target, []):
            if f"{module.name}.{scope}" == target or (module.name, scope, check) in known:
                continue
            known.add((module.name, scope, check))
            finding = Finding(module.file, line, "uses", f"{target}, which is flagged", check, module.name, scope)
            added.append(finding)
            pending.append((finding.component, check))
    return added


def _unscannable(module: str, file: str, why: str) -> Finding:
    return Finding(file, 0, "", why, UNSCANNABLE, module)


def _files(path: Path) -> list[Path]:
    """``path`` if it is a file; else every file and symbolic link under it. A link under it is listed, not followed."""
    if path.is_file():
        return [path]
    found: list[Path] = []
    for folder, folders, names in os.walk(path):
        linked = [d for d in folders if os.path.islink(os.path.join(folder, d))]
        found += [Path(folder) / name for name in [*names, *linked]]
    return sorted(found)


def _module_name(root: str, path: Path, file: Path) -> str:
    """The module a file (or a folder) under ``path``, a root's, is imported as."""
    if file == path:
        return root
    relative = file.relative_to(path)
    parts = list((relative.with_suffix("") if relative.suffix == ".py" else relative).parts)
    return ".".join([root, *(parts[:-1] if parts[-1] == "__init__" else parts)])


def _sources(root: str, path: Path) -> tuple[list[tuple[str, Path, bool]], list[Finding]]:
    """(module name, file, is a package) for every Python source file of one root, and what of it cannot be scanned:
    symbolic links that Python would import through, and compiled code with no source."""
    sources: list[tuple[str, Path, bool]] = []
    unscanned: list[Finding] = []
    for file in _files(path):
        if file != path and file.is_symlink():
            if file.suffix == ".py" or file.is_dir():
                why = "a symbolic link, which is not followed"
                unscanned.append(_unscannable(_module_name(root, path, file), str(file), why))
        elif file.suffix == ".py":
            sources.append((_module_name(root, path, file), file, file.name == "__init__.py"))
        elif file.suffix == ".pyc" and file.parent.name != "__pycache__":
            unscanned.append(_unscannable(root, str(file), "compiled code with no source"))
    return sources, unscanned


def _parse(name: str, file: Path, package: bool) -> tuple[_Module | None, list[Finding]]:
    try:
        tree = ast.parse(file.read_bytes(), filename=str(file))  # honors a BOM and a coding line
        module = _Module(name, str(file), package, tree)
        scanner = _Scanner(module)
        scanner.scope(tree.body, set())
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError) as e:
        return None, [_unscannable(name, str(file), f"cannot be parsed ({type(e).__name__})")]
    return module, scanner.findings


def _scan_root(root: str, paths: Sequence[Path]) -> tuple[dict[str, _Module], list[Finding]]:
    """The modules found under one root, and what it alone found or could not scan: not yet what uses a flagged name
    somewhere else (``_users``), which needs every root's modules together."""
    walked = [_sources(root, path) for path in paths]
    sources = [source for found, _ in walked for source in found]
    findings = [finding for _, unscanned in walked for finding in unscanned]
    modules: dict[str, _Module] = {}
    for name, file, package in sources:
        module, found = _parse(name, file, package)
        findings += found
        if module is not None:
            modules[name] = module
    if not sources:
        where = ", ".join(str(p) for p in paths) or "nowhere"
        findings.append(_unscannable(root, where, "there is no Python source to scan"))
    return modules, findings


def scan_roots(roots: Iterable[tuple[str, Sequence[Path]]]) -> list[Finding]:
    """Every finding under the module roots, each given with where its source is (none: the root is unscannable)."""
    findings: list[Finding] = []
    modules: dict[str, _Module] = {}
    for root, paths in roots:
        root_modules, root_findings = _scan_root(root, paths)
        modules.update(root_modules)
        findings += root_findings
    return findings + _users(modules, findings)


def scan_module_root(root: Path, module: str | None = None) -> list[Finding]:
    """Every finding under one module root: a package directory, or one ``.py`` file."""
    return scan_roots([(module or root.stem, [root] if root.exists() else [])])


def scan_source(source: str, filename: str) -> list[Finding]:
    """Every finding in one module's source."""
    name = Path(filename).stem
    try:
        tree = ast.parse(source, filename=filename)
    except (SyntaxError, ValueError) as e:
        return [_unscannable(name, filename, f"cannot be parsed ({type(e).__name__})")]
    module = _Module(name, filename, False, tree)
    scanner = _Scanner(module)
    scanner.scope(tree.body, set())
    return scanner.findings + _users({name: module}, scanner.findings)


def summarize(findings: Iterable[Finding], bases: Sequence[Path] = ()) -> list[dict[str, str]]:
    """One record per (component, check), saying where: what a build reads back and compliance judges."""
    grouped: dict[tuple[str, str], list[str]] = {}
    for finding in findings:
        text = str(finding)
        for base in bases:
            text = text.replace(f"{base}/", "")
        grouped.setdefault((finding.component, finding.check), []).append(text)
    records = []
    for (component, check), texts in sorted(grouped.items()):
        more = f" (and {len(texts) - 3} more)" if len(texts) > 3 else ""
        detail = _plain("; ".join(texts[:3])[:900] + more)
        records.append({"component": _plain(component)[:MAX_COMPONENT], "check": check, "detail": detail})
    return records


def _plain(text: str) -> str:
    """``text`` as one line of storable characters: it holds file names from the source scanned."""
    text = text.encode("utf-8", "replace").decode()
    return "".join(c if c.isprintable() else " " for c in text)


#: the longest component a record names, which is a module and class name from the source scanned
MAX_COMPONENT = 300

#: the most records added to a manifest, which travels in a build's report and log
_MAX_RECORDS = 200


def _within_limit(records: list[dict[str, str]], roots: Sequence[str]) -> list[dict[str, str]]:
    """The records, or as many as fit and each root marked as not wholly recorded."""
    if len(records) <= _MAX_RECORDS:
        return records
    why = f"{len(records)} findings, more than are recorded"
    return records[:_MAX_RECORDS] + [{"component": r, "check": UNSCANNABLE, "detail": why} for r in roots]


def installed_paths(root: str) -> list[Path]:
    """Where this interpreter would import a module root from, without importing it."""
    top, *rest = root.split(".")
    try:
        spec = importlib.util.find_spec(top)
    except (ImportError, ValueError):
        return []
    if spec is None:
        return []
    if spec.submodule_search_locations is not None:
        bases = [Path(p) for p in spec.submodule_search_locations]
    else:
        bases = [Path(spec.origin)] if spec.origin else []
    for part in rest:
        bases = [c for base in bases for c in (base / part, base / f"{part}.py") if c.exists()]
    return [p for p in bases if p.is_dir() or p.suffix == ".py"]


class OutOfTimeError(BaseException):
    """A scan's time is up. Not an ``Exception``, so nothing that handles one reading or parsing a file takes it."""


@contextmanager
def _time_budget(seconds: float) -> Iterator[None]:
    """Raise ``OutOfTimeError`` in what runs inside, once it has run for ``seconds`` (the main thread only)."""

    def expire(*_: object) -> None:
        raise OutOfTimeError

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds, 1)  # again each second, should one be lost in a destructor
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def records_of(roots: Sequence[str], paths_of: Callable[[str], list[Path]]) -> list[dict[str, str]]:
    """The records for module roots whose source ``paths_of`` finds. Each root, and the pass over what uses a
    flagged name across them, has its own time budget: one that runs out, or fails outright, is recorded as
    unscanned on its own, never as clean, and does not discard what another root, scanned within its own budget,
    already found. The budget is ``BUDGET_SECONDS``, scaled down by how many roots (plus that final pass) share one
    call, so the call's total time stays within ``TOTAL_BUDGET_SECONDS`` whatever its ``roots``."""
    slots = len(roots) + 1  # one per root, and one for what uses a flagged name across them
    budget = min(BUDGET_SECONDS, TOTAL_BUDGET_SECONDS / slots)
    modules: dict[str, _Module] = {}
    findings: list[Finding] = []
    bases: set[Path] = set()
    unscanned: list[dict[str, str]] = []
    for root in roots:
        try:
            with _time_budget(budget):
                paths = paths_of(root)
                root_modules, root_findings = _scan_root(root, paths)
        except OutOfTimeError:
            why = f"the source scan took more than {budget:g} s"
        except Exception as e:
            why = f"the source scan failed ({type(e).__name__})"
        else:
            bases.update(p.parent for p in paths)
            modules.update(root_modules)
            findings += root_findings
            continue
        unscanned.append({"component": root, "check": UNSCANNABLE, "detail": why})
    try:
        with _time_budget(budget):
            findings += _users(modules, findings)
    except (OutOfTimeError, Exception):  # noqa: S110 - what each root found on its own stands either way
        pass
    return summarize(findings, sorted(bases, key=lambda p: -len(str(p)))) + unscanned


def main(roots: Sequence[str]) -> None:
    """Read an interface manifest on stdin and print it with ``source_findings`` for the module roots given."""
    manifest = json.load(sys.stdin)
    manifest["source_findings"] = _within_limit(records_of(roots, installed_paths), roots)
    json.dump(manifest, sys.stdout)


if __name__ == "__main__":
    # the folder this script was written to is not where a root is found; with a safe path it was never added
    if not getattr(sys.flags, "safe_path", False):
        sys.path = sys.path[1:]
    main(sys.argv[1:])
