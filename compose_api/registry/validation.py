"""Check a submitted composite against the registry before it reaches the cluster (goal G6).

The container resolves process addresses itself, and will import any module it is told to, so this is the only
place a submission is checked. It reads every composite document in the upload -- in an OMEX archive, including
archives nested in a batch bundle -- and checks every process address against the manifest. It also refuses a file in
the upload that a simulator would unpickle (``uploads.py``), whatever the addresses.

The check holds only if the runner reads the upload the same way, so anything it could read differently is refused:
an archive member whose name is not the plain path it unpacks to, and an SBML upload that is not an XML model.
"""

import enum
import io
import json
import logging
import re
import zipfile
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, JsonValue

from compose_api.registry import uploads
from compose_api.registry.manifest import HPC_MINIMUM_LEVEL, SERVICE_BUNDLE, Manifest, RegistryEntry, load_manifest
from compose_api.simulation.models import SimulationFileType

logger = logging.getLogger(__name__)

_DOCUMENT_SUFFIXES = (".pbg", ".json")
_NESTED_ARCHIVE_SUFFIX = ".omex"
# A bundle nests archives one level deep; anything deeper is not something a client produces.
_MAX_NESTING = 3
# The most one upload may unpack to, summed over every member of every archive it nests, by the sizes the archives
# declare. A zip a few hundred KiB long can declare gigabytes; reading it whole into this pod's memory (which has no
# limit of its own), and parsing a document of that size, is what the check must not do. About ten times the largest
# real submission: 5,200 stored uploads, October 2025 to December 2026, declared 6 MiB at most (99% under 2.2 MiB).
_MAX_UNPACKED_BYTES = 64 * 1024 * 1024
# The most the composite documents of one upload may total. Documents are parsed and all held at once, and parsed JSON
# takes up to about fifty times its size (16 MiB of empty objects: about 0.9 GiB and 6 s), so this is the tighter of the
# two limits: about 2.5 times the largest real document, which is the largest real submission.
_MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
# The compressions a member is read in. zipfile decompresses a bz2 or lzma member whole before it cuts the result to
# the declared size, so only these two can be read within a bound (environments/artifact_extract.py reads the same two).
_READ_AS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
# How much of a bare SBML model is read to tell it from anything else (an XML model starts with `<`).
_SBML_START_BYTES = 64 * 1024
# Quotes, backslashes and control characters. The runner writes member paths into the document's JSON text before
# parsing it (environments/runner.py), so a name holding one could change what the document says.
_UNSAFE_NAME_CHARS = re.compile(r'["\\\x00-\x1f\x7f]')
# A `local:!module.Name` import target written inside a string, such as a type expression or a schema default.
_IMPORT_BY_PATH = re.compile(r"local:![A-Za-z_]")
# An `object[module.Class]` type, which makes the engine import the class it names (bigraph-schema's realize).
_OBJECT_TYPE = re.compile(r"\bobject\s*\[")
# The deepest a document may nest, and the most times a string may hold JSON that holds a string that holds JSON.
_MAX_DEPTH = 100
# What reading an upload can raise besides SubmissionRejectedError: ValueError covers bad JSON, a repeated key, a huge
# number and a bad member name (UnicodeDecodeError); NotImplementedError a zip version zipfile lacks.
_READ_FAILURES = (ValueError, OverflowError, NotImplementedError, EOFError, OSError, RuntimeError, RecursionError)
_MAX_DECODE_LEVELS = 8
# Keys from which the engine's `function` and `object` types import a module and call into it, with no `address`.
_CODE_KEYS = (("_class",), ("module", "attribute"), ("builder", "source_field"))


#: A process address as a document writes it: `local:<module>.<Class>`, or `{"protocol": ..., "data": ...}`.
Address = str | dict[str, Any]
REFUSED = "the composite names processes this service will not run"


class AddressPolicy(enum.StrEnum):
    ENFORCE = "enforce"
    WARN = "warn"


class AddressViolation(BaseModel):
    document: str
    address: str
    reason: str
    # Rejected under every policy, because the container would do something unsafe with it.
    always_rejected: bool = False


@dataclass(frozen=True)
class Standing:
    """What the version a run will use says about its components (docs/plan-environment-composition.md, step 5c):
    its members (a composed version's entries; None for another, whose bundle decides), each entry's computed level
    there (tested, failed, pending, untested), and the components a generic check refused there, with why: a class, or
    a module (every class under it), such as one that failed to import in the image."""

    label: str
    members: frozenset[str] | None = None
    levels: dict[str, str] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)


class SubmissionRejectedError(Exception):
    def __init__(self, message: str, violations: list[AddressViolation] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.violations = violations or []


def _is_plain_member_name(member: zipfile.ZipInfo) -> bool:
    """Whether a member unpacks to the path its name says. ``extractall`` drops empty, ``.`` and ``..`` parts, so
    ``a.pbg/.`` is checked as no document and unpacked as ``a.pbg``. A leading ``./``, which some tools write, is
    harmless."""
    name = member.filename.removeprefix("./")
    if member.is_dir():
        name = name.removesuffix("/")
        if not name:
            return True
    if member.filename != member.orig_filename:  # an extra field renames it, which not every Python applies
        return False
    return not _UNSAFE_NAME_CHARS.search(name) and all(part not in ("", ".", "..") for part in name.split("/"))


def _size(count: int) -> str:
    return f"{count / 2**20:.1f} MiB" if count >= 2**20 else f"{count} bytes"


class _Budget:
    """What is left of the bytes one upload may spend on something, shared by the archives it nests. A nested archive
    is charged its own bytes, which are held while it is read, and then its members', so it counts twice."""

    def __init__(self, limit: int, what: str) -> None:
        self.limit = limit
        self.left = limit
        self.what = what

    def take(self, size: int, name: str) -> None:
        """Spend ``size`` bytes on ``name`` before it is read; refuse the upload when they are not there."""
        if size > self.left:
            past = f"the {self.limit // 2**20} MiB it may {self.what} in all"
            used = f"{_size(self.limit - self.left)} already used"
            raise SubmissionRejectedError(f"{name} ({_size(size)}) would take the upload past {past} ({used})")
        self.left -= size


def _archive_members(
    data: bytes, name: str, depth: int = 0, unpacked: _Budget | None = None
) -> Iterator[tuple[str, bytes]]:
    """Every file in an archive, by name, with the files of nested archives in place of the archives. A member that
    cannot be read (a bad checksum, encryption, a compression method zipfile lacks) is refused: the run could not read
    it either. A member is read only in a compression that can be read within a bound, and only up to its declared
    size, once that size fits what the upload may unpack to. Reading stops at the declared size: a header that
    understates it gets the member cut short (and the checksum fails unless it was forged too), never read whole."""
    unpacked = unpacked or _Budget(_MAX_UNPACKED_BYTES, "unpack to")
    if depth > _MAX_NESTING:
        raise SubmissionRejectedError(f"{name}: archives are nested more than {_MAX_NESTING} deep")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise SubmissionRejectedError(f"{name} is not a valid OMEX (zip) archive") from e
    with archive:
        for member in archive.infolist():
            if not _is_plain_member_name(member):
                why = f"a member name that is not a plain path: {member.filename!r}"
                raise SubmissionRejectedError(f"{name} holds {why}")
            if member.is_dir():
                continue
            member_name = f"{name}/{member.filename}"
            if member.compress_type not in _READ_AS:
                why = "compressed in a way this check does not read (use deflate)"
                raise SubmissionRejectedError(f"{member_name} is {why}")
            unpacked.take(member.file_size, member_name)
            try:
                with archive.open(member) as stream:
                    content = stream.read(member.file_size)
            except Exception as e:  # zipfile raises many kinds for a member it cannot read
                raise SubmissionRejectedError(f"{member_name} cannot be read ({type(e).__name__}: {e})") from e
            if member.filename.lower().endswith(_NESTED_ARCHIVE_SUFFIX):
                yield from _archive_members(content, member_name, depth + 1, unpacked)
            else:
                yield member_name, content


def _documents_in_archive(data: bytes, name: str, documents: _Budget) -> Iterator[tuple[str, Any]]:
    for member_name, content in _archive_members(data, name):
        if member_name.lower().endswith(_DOCUMENT_SUFFIXES):
            yield member_name, _parse_document(content, member_name, documents)


class _DuplicateKeyError(ValueError):
    pass


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Refuse a repeated key: only the last one is checked, and the runner's file-name substitution can rename it."""
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise _DuplicateKeyError("a key is repeated")
    return mapping


def _too_deep(node: JsonValue, limit: int = _MAX_DEPTH) -> bool:
    """Whether a document nests deeper than `limit` (iterative, so a deep one cannot exhaust the stack here)."""
    stack = [(node, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > limit:
            return True
        if isinstance(current, dict):
            stack.extend((value, depth + 1) for value in current.values())
        elif isinstance(current, list):
            stack.extend((value, depth + 1) for value in current)
    return False


def _parse_document(data: bytes, name: str, documents: _Budget) -> JsonValue:
    documents.take(len(data), name)  # before it is parsed
    try:
        document: JsonValue = json.loads(data, object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as e:  # ValueError: bad JSON, a repeat key, a huge number
        raise SubmissionRejectedError(f"{name} is not a valid JSON composite document") from e
    if _too_deep(document):
        raise SubmissionRejectedError(f"{name} nests more than {_MAX_DEPTH} levels deep")
    return document


def _decode_like_engine(text: str) -> JsonValue | None:
    """What the engine makes of a string value: bigraph-schema's realize decodes one that starts with `{` or `[` as
    JSON, and one that starts with `(` as a JSON list of what is inside the parentheses (Map, List, Tuple, Node and
    plain mappings all do). None if it is not JSON, when the engine keeps the string."""
    text = text.lstrip()  # the engine does not strip; reading a little more than it does only refuses more
    decoded: JsonValue
    try:
        if text.startswith(("{", "[")):
            decoded = json.loads(text, object_pairs_hook=_unique_keys)
            return decoded
        if text.startswith("("):
            decoded = json.loads("[" + text[1:-1] + "]", object_pairs_hook=_unique_keys)
            return decoded
    except json.JSONDecodeError:
        return None
    except (ValueError, RecursionError) as e:  # a repeat key, a huge number, too deep: the engine would read it
        raise SubmissionRejectedError("a string value holds JSON this check cannot read safely") from e
    return None


def _decoded_roots(node: JsonValue, level: int = 0) -> Iterator[JsonValue]:
    """Every structure the engine builds by decoding a string value of the document, and those inside them in turn.
    The engine decodes them as it realizes a value, so a form the check refuses must be refused there too."""
    if isinstance(node, str):
        decoded = _decode_like_engine(node)
        if decoded is not None:
            if level >= _MAX_DECODE_LEVELS or _too_deep(decoded):
                raise SubmissionRejectedError("a string value holds JSON nested too deeply to check")
            yield decoded
            yield from _decoded_roots(decoded, level + 1)
    elif isinstance(node, dict):
        for key, value in node.items():  # the engine realizes a map's keys too, a tuple-typed one from JSON text
            yield from _decoded_roots(key, level)
            yield from _decoded_roots(value, level)
    elif isinstance(node, list):
        for item in node:
            yield from _decoded_roots(item, level)


def _is_address(value: JsonValue) -> bool:
    """Whether the engine would resolve this value of an `address` key. A mapping needs only `data`: the engine takes
    a missing `protocol` to be `local`."""
    if isinstance(value, dict):
        return "protocol" in value or isinstance(value.get("data"), str)
    return isinstance(value, str)


def _text_reasons(text: str) -> Iterator[tuple[str, str]]:
    if _IMPORT_BY_PATH.search(text):
        yield text, "the `local:!` form imports arbitrary modules and is never accepted"
    if _OBJECT_TYPE.search(text):
        yield text, "an `object[...]` type imports the class it names and is never accepted"


def _code_reasons(node: JsonValue) -> Iterator[tuple[str, str]]:
    """(text, why) for everything besides an edge's address that would make the engine import code."""
    if isinstance(node, str):
        yield from _text_reasons(node)
    elif isinstance(node, dict):
        for keys in _CODE_KEYS:
            if all(key in node for key in keys):
                named = ", ".join(f"`{key}`" for key in keys)
                yield str({key: node[key] for key in keys}), f"{named} imports arbitrary code and is never accepted"
        for key, value in node.items():
            yield from _text_reasons(key)
            if not (key == "address" and isinstance(value, str)):  # an address string is check_address's to report
                yield from _code_reasons(value)
    elif isinstance(node, list):
        for item in node:
            yield from _code_reasons(item)


def _addresses(node: JsonValue) -> Iterator[Address]:
    """Every process address in a document, in string or {protocol, data} form.

    A dict under an `address` key is searched further, address or not: the key may also just name a store that holds
    edges of its own.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "address" and isinstance(value, str | dict) and _is_address(value):
                yield value
            yield from _addresses(value)
    elif isinstance(node, list):
        for item in node:
            yield from _addresses(item)


def _split_address(address: Address) -> tuple[str, str | None]:
    """(protocol, target) for an address in string or {protocol, data} form; the protocol defaults to `local`, as in
    the engine."""
    if isinstance(address, dict):
        target = address.get("data")
        return str(address.get("protocol", "local")), target if isinstance(target, str) else None
    if ":" in address:
        protocol, target = address.split(":", 1)
        return protocol, target
    return "local", address


def _unsafe_reason(protocol: str, target: str | None) -> str | None:
    """Why the container would do something unsafe with this address, if it would."""
    if protocol != "local":
        return f"protocol `{protocol}` is not accepted; only `local` runs on the service"
    if target is None:
        return "address data must be a string naming a registered class"
    if target.startswith("!"):
        return "the `local:!` form imports arbitrary modules and is never accepted"
    return None


def _registry_reason(
    target: str, manifest: Manifest, standing: Standing | None = None, environment: str = SERVICE_BUNDLE
) -> str | None:
    """Why the registry does not allow this class on the service, if it does not. With the ``standing`` of the version
    the run will use, that version decides first: a component a generic check refused there is refused alone; an
    entry that failed its cases there is refused, one that passed them is accepted; otherwise the manifest's level
    stands (an entry with no cases yet, or whose cases are still running)."""
    module, _, class_name = target.rpartition(".")
    if not module or not class_name:
        return "short names are ambiguous across packages; use the qualified form `local:<module>.<Class>`"
    entry = manifest.entry_for_module(module)
    if entry is None:
        return f"module `{module}` is not provided by any registered simulator"
    if entry.kind == "core":
        return _core_reason(entry, standing, environment)
    return _component_reason(entry, target, standing, environment)


def _level_reason(entry: RegistryEntry) -> str | None:
    if not entry.level.at_least(HPC_MINIMUM_LEVEL):
        return (
            f"registry entry `{entry.id}` is at level `{entry.level}`; the service runs `{HPC_MINIMUM_LEVEL}` or higher"
        )
    return None


def _component_reason(entry: RegistryEntry, target: str, standing: Standing | None, environment: str) -> str | None:
    """Why a component's (or library's) class is not allowed in the version the run will use, if it is not."""
    if standing is not None:
        refused = next((r for r in standing.refused if target == r or target.startswith(r + ".")), None)
        if refused is not None:
            return f"`{refused}` is refused in {standing.label}: {standing.refused[refused]}"
        if standing.members is not None and entry.id not in standing.members:
            return f"registry entry `{entry.id}` is not part of {standing.label}"
        level = standing.levels.get(entry.id)
        if level == "failed":
            return f"registry entry `{entry.id}` failed its compliance cases in {standing.label}"
        if level == "pending":
            # a new version is the least proven: its own cases decide, so nothing runs it before they finish (run 2
            # of sbml-test-suite-sample ran on registry_env@6 while the cases that failed it were still running)
            return (
                f"registry entry `{entry.id}`'s compliance cases are still running in {standing.label}; it runs "
                "there once they pass"
            )
        if level == "tested":
            return None
    level_reason = _level_reason(entry)
    if level_reason is not None:
        return level_reason
    # the environment the run will use provides it (D7.10): a composed version's members decide above; otherwise its
    # bundle does
    if (standing is None or standing.members is None) and environment not in entry.bundles:
        return f"registry entry `{entry.id}` is not installed in the environment `{environment}`"
    return None


def _core_reason(entry: RegistryEntry, standing: Standing | None, environment: str) -> str | None:
    """Why a core entry's class is not allowed here, if it is not: every composed version installs the core (a
    standing with members), and a prebuilt image provides it when its environment is among the entry's bundles."""
    level_reason = _level_reason(entry)
    if level_reason is not None:
        return level_reason
    if (standing is not None and standing.members is not None) or environment in entry.bundles:
        return None
    where = standing.label if standing is not None else f"the environment `{environment}`"
    return f"registry entry `{entry.id}` is provided by composed versions, and {where} is not one"


def check_address(
    address: Address,
    document: str,
    manifest: Manifest,
    standing: Standing | None = None,
    environment: str = SERVICE_BUNDLE,
) -> AddressViolation | None:
    protocol, target = _split_address(address)
    unsafe = _unsafe_reason(protocol, target)
    if unsafe is not None or target is None:
        reason = unsafe or "address data must be a string naming a registered class"
        return AddressViolation(document=document, address=str(address), reason=reason, always_rejected=True)
    refused = _registry_reason(manifest.qualified(target), manifest, standing, environment)
    if refused is not None:
        return AddressViolation(document=document, address=str(address), reason=refused)
    return None


def _documents(path: Path, file_type: SimulationFileType) -> list[tuple[str, Any]]:
    """Every composite document in a submitted file, by name, and after each the structures the engine decodes out of
    its string values, under the same name. Raises SubmissionRejectedError if it cannot be read: a check that cannot
    read an upload refuses it, whatever way reading fails."""
    try:
        return [
            (name, root)
            for name, document in _read_documents(path, file_type)
            for root in (document, *_decoded_roots(document))
        ]
    except SubmissionRejectedError:
        raise
    except _READ_FAILURES as e:
        raise SubmissionRejectedError(f"{path.name} could not be checked ({type(e).__name__}) and is refused") from e


def _read_upload(path: Path) -> bytes:
    """The bytes of an upload, refused before they are read when the file is longer than a submission may unpack to
    (the largest real upload is under 6 MiB)."""
    if path.stat().st_size > _MAX_UNPACKED_BYTES:
        limit = _MAX_UNPACKED_BYTES // 2**20
        raise SubmissionRejectedError(f"{path.name} is larger than the {limit} MiB a submission may be")
    return path.read_bytes()


def _read_documents(path: Path, file_type: SimulationFileType) -> list[tuple[str, Any]]:
    budget = _Budget(_MAX_DOCUMENT_BYTES, "hold as composite documents")
    match file_type:
        case SimulationFileType.OMEX:
            documents = list(_documents_in_archive(_read_upload(path), path.name, budget))
            if not documents:
                raise SubmissionRejectedError(f"{path.name} contains no composite document (.pbg or .json)")
            return documents
        case SimulationFileType.PBG:
            return [(path.name, _parse_document(_read_upload(path), path.name, budget))]
        case SimulationFileType.SBML:
            # A bare model carries no process addresses; the service chooses the simulator. It must be one: a runner
            # that tried it as an archive would run documents this check never read.
            with path.open("rb") as model:  # only its start is read: a model has no size limit here
                start = model.read(_SBML_START_BYTES)
            if not start.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<") or zipfile.is_zipfile(path):
                raise SubmissionRejectedError(f"{path.name} is not an SBML (XML) model")
            return []


def class_targets(path: Path, file_type: SimulationFileType) -> list[str]:
    """The `<module>.<Class>` every safe `local:` address in a submitted file names, which is what an environment is
    inferred from (docs/plan-environment-composition.md, D7.2); the unsafe forms are `check_address`'s to refuse."""
    targets = []
    for _, document in _documents(path, file_type):
        for address in _addresses(document):
            protocol, target = _split_address(address)
            if _unsafe_reason(protocol, target) is None and target is not None:
                targets.append(target)
    return targets


def unregistered_violations(path: Path, file_type: SimulationFileType, manifest: Manifest) -> list[AddressViolation]:
    """What `check_address` says about every safe address in a submitted file whose class is under no registry entry:
    refused in any environment, so a run that names one is refused before an environment is inferred for it."""
    violations = []
    for name, document in _documents(path, file_type):
        for address in _addresses(document):
            protocol, target = _split_address(address)
            if _unsafe_reason(protocol, target) is not None or target is None:
                continue
            if manifest.entry_for_module(manifest.qualified(target).rpartition(".")[0]) is None:
                violation = check_address(address, name, manifest)
                if violation is not None:
                    violations.append(violation)
    return violations


def unprovided_violations(
    path: Path, file_type: SimulationFileType, manifest: Manifest, provided: Collection[str], environment: str
) -> list[AddressViolation]:
    """Every safe address in a submitted file whose class (`<module>.<Class>`) is not among ``provided``, the classes
    ``environment``'s image advertises (its interface manifest, read back from the image), each naming the class."""
    violations = []
    for name, document in _documents(path, file_type):
        for address in _addresses(document):
            protocol, target = _split_address(address)
            if _unsafe_reason(protocol, target) is not None or target is None:
                continue
            qualified = manifest.qualified(target)
            if qualified not in provided:
                reason = f"`{qualified}` is not among the classes {environment} provides"
                violations.append(AddressViolation(document=name, address=str(address), reason=reason))
    return violations


def find_violations(
    path: Path,
    file_type: SimulationFileType,
    manifest: Manifest,
    standing: Standing | None = None,
    environment: str = SERVICE_BUNDLE,
) -> list[AddressViolation]:
    """Check every address in a submitted file against what ``environment`` provides. Raises SubmissionRejectedError
    if the file cannot be read."""
    violations = []
    for name, document in _documents(path, file_type):
        for address in _addresses(document):
            violation = check_address(address, name, manifest, standing, environment)
            if violation is not None:
                violations.append(violation)
        violations.extend(
            AddressViolation(document=name, address=text, reason=why, always_rejected=True)
            for text, why in _code_reasons(document)
        )
    return violations


def find_unsafe_files(path: Path, file_type: SimulationFileType) -> list[str]:
    """The files in a submitted archive that a simulator would unpickle, each as ``<member>: <why>``
    (``uploads.py``). A bare document or model brings no other file. Raises SubmissionRejectedError if the archive
    cannot be read."""
    if file_type != SimulationFileType.OMEX:
        return []
    try:
        return [
            f"{member}: {hazard}"
            for member, content in _archive_members(_read_upload(path), path.name)
            for hazard in uploads.hdf5_hazards(content)
        ]
    except _READ_FAILURES as e:
        raise SubmissionRejectedError(f"{path.name} could not be checked ({type(e).__name__}) and is refused") from e


def validate_submission(
    path: Path,
    file_type: SimulationFileType,
    policy: AddressPolicy,
    *,
    registry: bool = True,
    standing: Standing | None = None,
    environment: str = SERVICE_BUNDLE,
    manifest: Manifest | None = None,
) -> list[AddressViolation]:
    """Raise SubmissionRejectedError if the submission may not run; return any violations tolerated under `warn`.

    ``standing`` is what the version the run will use says about its components (step 5c; ``admission.standing``).
    ``manifest`` is the one the caller may use (``registry.access.usable``; the whole manifest by default), so a
    private repository's class is refused to a caller without its role exactly as an unregistered one is.

    `registry=False` is for a prebuilt simulator's image, which brings processes this registry does not describe:
    only the addresses the container would do something unsafe with (`local:!`, any other protocol) are refused.
    A file a simulator would unpickle is refused for every image and under every policy.
    """
    if unsafe := find_unsafe_files(path, file_type):
        raise SubmissionRejectedError(
            "the upload holds data a simulator would unpickle, which can run code: " + "; ".join(unsafe)
        )
    violations = find_violations(path, file_type, manifest or load_manifest(), standing, environment)
    if not registry:
        violations = [v for v in violations if v.always_rejected]
    if not violations:
        return []
    blocking = violations if policy == AddressPolicy.ENFORCE else [v for v in violations if v.always_rejected]
    if blocking:
        raise SubmissionRejectedError(REFUSED, blocking)
    for v in violations:
        logger.warning("Accepted under address_policy=warn: %s in %s: %s", v.address, v.document, v.reason)
    return violations
