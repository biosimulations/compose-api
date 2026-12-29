"""``config_scan`` over registry entries' source at their pins, before a manifest change merges.

    python -m compose_api.registry.source_check --base origin/main   # the entries this change adds or moves
    python -m compose_api.registry.source_check --all                # every installable entry
    python -m compose_api.registry.source_check --entry viva-maboss  # one

Fetches what each entry pins (a git commit, a wheel by URL, a PyPI release) without installing or running any of it,
scans its ``module_roots``, and prints what it finds and what it cannot fetch. It exits 0 while the scan is report only
(``config_scan.ENFORCED``); enforced, it fails on a finding the entry does not accept (``accepted_findings``) or on
source that cannot be fetched. A private repository's entry (``access_role``) is reported and left to the scan of the
image that holds it. A build scans what actually got installed, what ``requires`` pulls in included; this is the
earlier look at the same thing.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import yaml

from compose_api.registry import config_scan
from compose_api.registry.manifest import RegistryEntry, load_manifest

_MANIFEST = "compose_api/registry/manifest.yaml"
#: what an entry's pin is made of: a change to any of these is a change to the source that runs
_PINNED = ("install", "version", "commit", "module_roots", "accepted_findings")
_SKIPPED_FOLDERS = frozenset({"tests", "test", "docs", "examples", "node_modules", ".git"})


def changed_entries(before: str, after: str) -> set[str]:
    """The ids of entries in manifest text ``after`` that are new, or pinned otherwise than in ``before``."""

    def pins(text: str) -> dict[str, list[Any]]:
        entries = (yaml.safe_load(text) or {}).get("entries") or []
        return {e["id"]: [e.get(key) for key in _PINNED] for e in entries}

    old = pins(before)
    return {entry_id for entry_id, pin in pins(after).items() if old.get(entry_id) != pin}


def _download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"{url} is not an https URL")
    with urllib.request.urlopen(url, timeout=120) as response:  # noqa: S310 - https only
        data: bytes = response.read()
    return data


def _unpack(data: bytes, name: str, into: Path) -> None:
    if name.endswith((".whl", ".zip")):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(into)  # noqa: S202 - zipfile keeps members inside
    else:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.extractall(into, filter="data")


def fetch(entry: RegistryEntry, into: Path) -> None:
    """The entry's source at its pin, in ``into``."""
    install = entry.install
    if install is None:
        raise ValueError("it has no install to fetch")
    if install.git is not None:
        for command in (
            ["git", "init", "-q"],
            ["git", "fetch", "-q", "--depth", "1", "--", install.git, str(install.commit)],
            ["git", "checkout", "-q", "FETCH_HEAD"],
        ):
            subprocess.run(command, cwd=into, check=True, capture_output=True, timeout=600)  # noqa: S603
    elif install.url is not None:
        data = _download(install.url)
        if hashlib.sha256(data).hexdigest() != install.sha256:
            raise ValueError("the wheel does not have its pinned sha256")
        _unpack(data, install.url, into)
    else:
        release = json.loads(_download(f"https://pypi.org/pypi/{install.pypi}/{install.version}/json"))
        files = release["urls"]
        wheels = sorted(
            (f for f in files if f["packagetype"] == "bdist_wheel"),
            key=lambda f: not f["filename"].endswith("-none-any.whl"),
        )
        chosen = (wheels or files)[0]
        data = _download(chosen["url"])
        if hashlib.sha256(data).hexdigest() != chosen["digests"]["sha256"]:
            raise ValueError("the release file does not have the digest PyPI gives for it")
        _unpack(data, chosen["filename"], into)


def locate(tree: Path, root: str) -> list[Path]:
    """Where a module root's source is in a fetched tree: the shallowest package (or module) of its top name."""
    top, *rest = root.split(".")

    def depth(path: Path) -> int:
        return len(path.relative_to(tree).parts)

    found = [
        p
        for p in [*tree.rglob(top), *tree.rglob(f"{top}.py")]
        if (p.is_dir() and any(p.rglob("*.py"))) or (p.is_file() and p.suffix == ".py")
        if not _SKIPPED_FOLDERS & set(p.relative_to(tree).parts[:-1])
    ]
    if not found:
        return []
    shallowest = min(depth(p) for p in found)
    bases = [p for p in found if depth(p) == shallowest]
    for part in rest:
        bases = [c for base in bases for c in (base / part, base / f"{part}.py") if c.exists()]
    return [p for p in bases if p.resolve().is_relative_to(tree.resolve())]  # not through a link out of the tree


def check_entry(entry: RegistryEntry, tree: Path) -> list[tuple[dict[str, str], bool]]:
    """The findings over an entry's fetched source, each with whether the entry accepts it."""
    records = config_scan.records_of(entry.module_roots, lambda root: locate(tree, root))
    accepted = {(a.component, a.check) for a in entry.accepted_findings}
    return [(record, (record["component"], record["check"]) in accepted) for record in records]


def check(entries: list[RegistryEntry]) -> int:
    """Print what the scan finds in each entry. Enforced, 1 when anything is found and not accepted, or cannot be
    fetched; otherwise 0."""
    failed = 0
    for entry in entries:
        if entry.access_role is not None:
            print(f"{entry.id}: private, not fetched here (scanned in the image)")
            continue
        with tempfile.TemporaryDirectory() as folder:
            try:
                fetch(entry, Path(folder))
                results = check_entry(entry, Path(folder))
            except Exception as e:
                print(f"{entry.id}: could not be fetched ({type(e).__name__}: {e})")
                failed += 1
                continue
        if not results:
            print(f"{entry.id}: nothing found")
        for record, accepted in results:
            mark = "accepted" if accepted else "REFUSED" if config_scan.ENFORCED else "reported"
            print(f"{entry.id}: {mark} {record['component']} [{record['check']}] {record['detail']}")
            failed += not accepted
    if failed and not config_scan.ENFORCED:
        print(f"report only: {failed} to look at; nothing is refused and this check does not fail")
    return 1 if failed and config_scan.ENFORCED else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--base", help="the git ref the change is against")
    which.add_argument("--all", action="store_true")
    which.add_argument("--entry", action="append")
    args = parser.parse_args(argv)
    entries = [e for e in load_manifest().entries if e.module_roots and e.install is not None]
    if args.base:
        before = subprocess.run(  # noqa: S603
            ["git", "show", f"{args.base}:{_MANIFEST}"],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        wanted = changed_entries(before, Path(_MANIFEST).read_text())
        entries = [e for e in entries if e.id in wanted]
        print(f"{len(entries)} installable entries added or moved against {args.base}")
    elif args.entry:
        unknown = set(args.entry) - {e.id for e in entries}
        if unknown:
            parser.error(f"no installable entry: {', '.join(sorted(unknown))}")
        entries = [e for e in entries if e.id in args.entry]
    return check(entries)


if __name__ == "__main__":
    sys.exit(main())
