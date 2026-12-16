"""The conversion Job's own two steps for a private build's image (docs/plan-builder-versions.md, step 6): ``fence``
and ``extract``. They run in compose-api's own image and import nothing of this service (the standard library only: no
settings, no database, no GitHub client), and they hold no token: the API process has already downloaded the run's
artifact, a zip, to the shared store (`builder_artifacts.download_zip`), and the Job's ``stage`` step has copied it to
scratch, unopened; these steps mount nothing of the shared store.

``python -m compose_api.environments.artifact_extract fence|extract``, configured by environment variables.

* ``fence``, first: the Job's pod must have no network (a NetworkPolicy selects it by a label and allows nothing). The
  step tries a TCP connection to the cluster's API server and to a public address, and fails the Job if either is
  accepted, so a cluster that does not enforce the policy, or a Job whose label no longer matches it, never reaches the
  untrusted archive.
* ``extract``: the zip's one member, ``image.tar``, written to scratch, only if it is exactly the size and sha256 the
  build's trusted publish job measured of it, and no step of it can write more than that size.

A failure is one line on stderr, prefixed ``LINE_PREFIX``, which the service reads back as the version's reason.
"""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import sys
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import IO

IMAGE_MEMBER = "image.tar"
#: the staged zip's name in the folder the API downloads it to, and in the Job's scratch
STAGED_ZIP = "image.zip"
#: what a zip adds around the image.tar it holds (headers, directory); the cap itself is on the image.tar
ZIP_OVERHEAD_BYTES = 1024 * 1024
#: what a failing step's line starts with: the service reads these lines back from the steps' logs
LINE_PREFIX = "builder artifact: "
#: a public address the fence tries: no network at all means this is not reached either (an address, never a name)
EXTERNAL_TARGET = ("1.1.1.1", 443)
FENCE_TIMEOUT_SECONDS = 3.0
_CHUNK = 1024 * 1024
_ZIP_UNIX = 3  # the zip's create_system for a Unix archiver: its external attributes carry the file type
_ENCRYPTED = 0x1
#: the compressions of a zip member this step reads: GitHub's artifact zip is deflated (stored at compression level 0)
_READ_AS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
#: what reading a corrupt or unsupported zip raises, apart from `zipfile.BadZipFile`
_UNREADABLE = (zipfile.BadZipFile, zlib.error, NotImplementedError, EOFError)


class ArtifactError(Exception):
    """The run's image is not the image the builder reported, or is not a zip that can be trusted; the message says
    which."""


def fence_targets(env: Mapping[str, str]) -> list[tuple[str, int]]:
    """What the fence tries to connect to: the cluster's API server (the address every pod is given, which any pod can
    reach unless a policy stops it) and a public address. Refuses when the pod was not given the former: a check that
    cannot be made is a failed check."""
    try:
        api = (env["KUBERNETES_SERVICE_HOST"], int(env["KUBERNETES_SERVICE_PORT"]))
    except (KeyError, ValueError) as e:
        raise ArtifactError(
            "the pod was not given the Kubernetes API server's address, so its network cannot be checked"
        ) from e
    return [api, EXTERNAL_TARGET]


def reachable(targets: Iterable[tuple[str, int]], timeout: float = FENCE_TIMEOUT_SECONDS) -> list[str]:
    """The targets (``host:port``) that accept a TCP connection within ``timeout`` seconds each."""
    accepted: list[str] = []
    for host, port in targets:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                accepted.append(f"{host}:{port}")
        except OSError:  # refused, unreachable, dropped (timed out): the answer wanted
            continue
    return accepted


def fence(env: Mapping[str, str], timeout: float = FENCE_TIMEOUT_SECONDS) -> None:
    """Raise `ArtifactError` when the pod can open a connection to any of `fence_targets`."""
    accepted = reachable(fence_targets(env), timeout)
    if accepted:
        raise ArtifactError(
            f"this pod can open connections to {', '.join(accepted)}: the network policy that keeps it offline is not "
            "in force, so the image is not opened. An administrator checks the cluster's NetworkPolicy support"
        )


def _member(archive: zipfile.ZipFile, expected_bytes: int) -> zipfile.ZipInfo:
    """The one member, which must be exactly ``image.tar``, a regular file (no symlink, directory or path), unencrypted,
    stored or deflated, of at most ``expected_bytes`` declared bytes: all checked before anything is extracted."""
    members = archive.infolist()
    if len(members) != 1:
        raise ArtifactError(f"the image artifact must hold exactly one file, found {len(members)}")
    (info,) = members
    if info.filename != IMAGE_MEMBER or "/" in info.filename or "\\" in info.filename:
        # not echoed: the name is the untrusted archive's, and this line is read back as the version's reason
        raise ArtifactError(f"the image artifact must hold only {IMAGE_MEMBER}, and its file has another name")
    if info.is_dir():
        raise ArtifactError(f"{IMAGE_MEMBER} is a directory")
    if info.flag_bits & _ENCRYPTED:
        raise ArtifactError(f"{IMAGE_MEMBER} is encrypted")
    if info.compress_type not in _READ_AS:
        # bzip2 and lzma streams are expanded by the standard library with no bound on what one read holds in memory:
        # a few hundred bytes can ask for hundreds of megabytes. GitHub's zip is deflated (or stored): nothing else is
        # read
        raise ArtifactError(f"{IMAGE_MEMBER} is compressed in a way this step does not read")
    kind = stat.S_IFMT(info.external_attr >> 16) if info.create_system == _ZIP_UNIX else 0
    if kind == stat.S_IFLNK:
        raise ArtifactError(f"{IMAGE_MEMBER} is a symbolic link")
    if kind not in (0, stat.S_IFREG):  # a type its archiver left unset is a plain file; the member is only ever read
        raise ArtifactError(f"{IMAGE_MEMBER} is not a regular file")
    if info.file_size > expected_bytes:
        raise ArtifactError(f"{IMAGE_MEMBER} declares {info.file_size} bytes, more than the {expected_bytes} reported")
    return info


def _copy(source: IO[bytes], out: IO[bytes], size: int, update: Callable[[bytes], None]) -> int:
    """Copy ``source`` to ``out`` and return its length, stopping (ArtifactError) before anything past ``size``."""
    written = 0
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        written += len(chunk)
        if written > size:  # never write past the size the report declared
            raise ArtifactError(f"the image is larger than the {size} bytes the build reported")
        update(chunk)
        out.write(chunk)
    return written


def extract(zip_path: Path, dest: Path, sha256: str, size: int, max_bytes: int) -> None:
    """Write the zip's ``image.tar`` to ``dest`` (mode 0600), only if it is exactly ``size`` bytes and hashes to
    ``sha256``. Refused before anything is read when the image or the zip is over ``max_bytes`` (the zip by the overhead
    a zip adds), or the zip is not a regular file. Raises `ArtifactError` otherwise and leaves no file behind."""
    if size > max_bytes:
        raise ArtifactError(f"the image is larger than the {max_bytes}-byte cap")
    status = zip_path.lstat()
    if not stat.S_ISREG(status.st_mode):
        raise ArtifactError("the staged download is not a regular file")
    if status.st_size > max_bytes + ZIP_OVERHEAD_BYTES:
        raise ArtifactError(f"the staged download is larger than the {max_bytes}-byte cap allows")
    partial = dest.parent / (dest.name + ".part")
    digest = hashlib.sha256()
    try:
        with zipfile.ZipFile(zip_path) as archive:
            info = _member(archive, size)
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out, archive.open(info) as source:
                written = _copy(source, out, size, digest.update)
    except _UNREADABLE as e:
        partial.unlink(missing_ok=True)
        raise ArtifactError(f"the image artifact cannot be read as a zip file ({type(e).__name__})") from e
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if written != size or digest.hexdigest() != sha256:
        partial.unlink(missing_ok=True)
        raise ArtifactError(f"the image does not match the build report: {written} bytes, sha256 {digest.hexdigest()}")
    os.replace(partial, dest)


def _extract(env: Mapping[str, str]) -> str:
    extract(
        Path(env["ZIP"]),
        Path(env["DEST"]),
        env["SHA256"],
        int(env["IMAGE_BYTES"]),
        int(env["MAX_BYTES"]),
    )
    return f"kept {env['DEST']}"


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    """The Job's entry point: ``fence`` or ``extract`` (``extract`` reads ZIP, DEST, SHA256, IMAGE_BYTES and MAX_BYTES
    from the environment). Prints one line on success; exits 1 with one `LINE_PREFIX` line on stderr otherwise."""
    args = list(sys.argv[1:] if argv is None else argv)
    environment = os.environ if env is None else env
    if len(args) != 1 or args[0] not in ("fence", "extract"):
        print("usage: python -m compose_api.environments.artifact_extract fence|extract", file=sys.stderr)
        return 2
    try:
        if args[0] == "fence":
            fence(environment)
            done = "the pod has no network"
        else:
            done = _extract(environment)
    except KeyError as e:
        print(f"{LINE_PREFIX}the step's setting {e.args[0]} is missing", file=sys.stderr)
        return 1
    except (ArtifactError, ValueError, OSError) as e:
        print(f"{LINE_PREFIX}{e}", file=sys.stderr)
        return 1
    print(done)  # not a failure's line: the service reads only the prefixed lines back as a reason
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
