"""What an environment version's image installed and provides (docs/plan-environment-versions.md, V7, steps 4b-4c).

The build Job reads them from the image it made (``build_k8s.inspect_script``) and places them beside it, as
``<hash>.installed.txt`` and ``<hash>.interfaces.json``. They are stored on the version when an administrator's build
finishes, and otherwise the first time a ready version without them is read: a version an implicit build made (a
run's) gets them too. Where the store is not mounted here, or a file was not written, nothing is stored.

A prebuilt version's image is pulled, not built, so it is read by a Job of its own that runs the image unprivileged
and prints the same two files (``build_k8s.inspection_job``).
"""

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from compose_api.db.database_service import DatabaseService
from compose_api.simulation import images
from compose_api.simulation.build_k8s import INSPECTIONS
from compose_api.simulation.hpc_utils import get_image_inspection_file
from compose_api.simulation.models import EnvironmentVersion

logger = logging.getLogger(__name__)


def _read(singularity_hash: str, kind: str) -> str | None:
    path = images.internal_path(str(get_image_inspection_file(singularity_hash, kind)))
    if path is None:
        return None
    try:
        return path.read_text()
    except (FileNotFoundError, UnicodeDecodeError):
        return None


def _parse(version: EnvironmentVersion, files: dict[str, str]) -> tuple[str | None, dict[str, Any] | None]:
    interfaces: dict[str, Any] | None = None
    if (text := files.get("interfaces.json")) is not None:
        try:
            interfaces = json.loads(text)
        except json.JSONDecodeError:
            logger.warning(f"{version.label}'s interfaces are not JSON; left out")
    return files.get("installed.txt"), interfaces


def _types(version: EnvironmentVersion, files: dict[str, str]) -> dict[str, Any]:
    try:
        tables = json.loads(files.get("types.json") or "{}")
    except json.JSONDecodeError:
        logger.warning(f"{version.label}'s type tables are not JSON; left out")
        return {}
    return tables if isinstance(tables, dict) else {}


def recorded_acceptances(version: EnvironmentVersion) -> list[dict[str, Any]]:
    """The accepted findings a version recorded when it was made (its entries' ``accepted``). Its lock Job checked
    their evidence at the entries' commits before it locked (build_k8s.evidence_script), so a locked version that
    records one has checked it. Only a composed version records them: a prebuilt or shared one, or one made before
    acceptances, accepts nothing."""
    from compose_api.environments import pixi

    if version.runtime_contract != pixi.RUNTIME_CONTRACT:
        return []
    return [dict(a) for e in (version.spec or {}).get("entries") or [] for a in e.get("accepted") or []]


def version_roots(version: EnvironmentVersion) -> list[str]:
    """The module roots a version provides: its entries' and the core's (a composed version records its entries),
    else its bundle's."""
    from compose_api.registry.environments import module_roots
    from compose_api.registry.manifest import load_manifest

    ids = [str(e["id"]) for e in (version.spec or {}).get("entries", []) if "id" in e]
    if not ids:
        return module_roots(version.environment)
    manifest = load_manifest()
    provided = [e for e in manifest.entries if e.id in ids] + manifest.core_entries()
    return sorted({root for e in provided for root in e.module_roots})


@dataclass(frozen=True)
class Readings:
    """What a version's image read back, and the generic compliance checks' findings over it (none to judge without
    its interfaces)."""

    installed: str | None
    interfaces: dict[str, Any] | None
    findings: list[dict[str, Any]] | None


def _findings(version: EnvironmentVersion, files: dict[str, str], interfaces: dict[str, Any]) -> list[dict[str, Any]]:
    """The generic compliance checks over what the version's image provides (environments/compliance.py, step 5)."""
    from compose_api.environments.compliance import accept, import_findings, port_findings, source_findings

    roots = version_roots(version)
    findings = (
        port_findings(interfaces, _types(version, files), roots)
        + import_findings(interfaces, roots, version.environment)
        + source_findings(interfaces, roots)
    )
    # a failure the version accepts stays on the record, marked, and refuses nothing (admission.standing_of)
    return [f.model_dump() for f in accept(findings, recorded_acceptances(version))]


def readings(version: EnvironmentVersion, files: dict[str, str]) -> Readings:
    """What ``files`` (an inspection's, step 4b) say the version's image installed and provides, and the generic
    compliance checks over them."""
    installed, interfaces = _parse(version, files)
    return Readings(installed, interfaces, None if interfaces is None else _findings(version, files, interfaces))


async def _store(
    database_service: DatabaseService, version: EnvironmentVersion, files: dict[str, str]
) -> tuple[str | None, dict[str, Any] | None]:
    """Store what was read back, and the generic compliance checks over it (environments/compliance.py, step 5)."""
    installed, interfaces = _parse(version, files)
    environments_db = database_service.get_environments_db()
    await environments_db.set_contents(version.database_id, installed, interfaces)
    if interfaces is not None:
        findings = await asyncio.to_thread(_findings, version, files, interfaces)  # bounded, but CPU: off the loop
        await environments_db.set_findings(version.database_id, findings)
    return installed, interfaces


async def inspect_prebuilt_version(database_service: DatabaseService, version: EnvironmentVersion) -> bool:
    """Run a prebuilt version's image in a Job of its own to read what it installed and provides (step 4c), and
    store them; whether anything was read."""
    from compose_api.simulation.build_k8s import inspect_prebuilt, inspection_of

    inspection = await inspection_of(version)
    if version.image is None or inspection is None:
        return False
    files = await inspect_prebuilt(version.image, inspection, uuid.uuid4().hex[:5])
    installed, interfaces = _parse(version, files)
    if installed is None and interfaces is None:
        logger.warning(f"Reading back {version.label} ({version.image}) found nothing")
        return False
    await _store(database_service, version, files)
    return True


async def inspect_shared_version(database_service: DatabaseService, version: EnvironmentVersion) -> bool:
    """Read back a shared version's image already built, in a Job of its own, then store what it read: for an image
    built before builds read images back (registry_env@1); whether anything was read."""
    from compose_api.simulation.build_k8s import inspection_of, reread_shared

    if version.simulator_id is None:
        return False
    simulator = await database_service.get_simulator_db().get_simulator(version.simulator_id)
    inspection = await inspection_of(version)
    if simulator is None or inspection is None:
        return False
    if not await reread_shared(simulator.container_def_hash, inspection, uuid.uuid4().hex[:5]):
        return False
    return await record_contents(database_service, version)


async def record_contents(database_service: DatabaseService, version: EnvironmentVersion) -> bool:
    """Store what the version's image installed and provides, if the build left them; whether anything was."""
    if version.simulator_id is None:
        return False
    simulator = await database_service.get_simulator_db().get_simulator(version.simulator_id)
    if simulator is None:
        return False
    files = {kind: text for kind in INSPECTIONS if (text := _read(simulator.container_def_hash, kind)) is not None}
    installed, interfaces = _parse(version, files)
    if installed is None and interfaces is None:
        return False
    await _store(database_service, version, files)
    return True
