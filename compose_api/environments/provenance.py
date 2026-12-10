"""Whether an image a user registers is what its environment's repository's CI built from a commit
(docs/plan-environment-versions.md, "User versions").

A prebuilt environment that declares `user_builds` (compose_api/registry/environments.py) names the repository, the
workflow and the image repository its user versions come from. Two independent readings of an image must name the same
commit before it is accepted:

- **its signed build provenance.** GitHub's `actions/attest` (v4; what `actions/attest-build-provenance` wraps) signs
  an in-toto statement (SLSA provenance v1) whose subject is the image's digest, with a certificate Sigstore issued to
  that very workflow run. The statement is fetched from GitHub's attestations API and verified with sigstore-python
  against Sigstore's public-good trust root, as its TUF repository serves it (signed metadata, so a key rotation
  arrives without an upgrade; fetched at most once a day per process and kept in the service user's cache directory).
  The certificate must say: issued for GitHub Actions, on a GitHub-hosted runner, for the declared repository and
  workflow file, at the commit.
- **its own label**, `org.opencontainers.image.revision`, read from its config in the registry: the commit the
  workflow built.

The label proposes the commit and the certificate must agree, so neither is trusted alone. What this proves: the image
was pushed and attested by a run, on GitHub's runners, of the declared workflow file as it stood at that commit of the
declared repository. It proves neither review nor what that workflow did: whoever can push a branch to the repository
can change the workflow on it, so the trust is in who may push there. That is why a user version is runnable by its
creator alone (compose_api/environments/versions.py), and why an environment's `user_builds` is a reviewed opt-in.

Only public images and repositories are read (anonymously): a private repository's attestations need GitHub
Enterprise Cloud and GitHub's own Sigstore instance, and its image a registry credential, which this service does not
hold yet.
"""

import asyncio
import base64
import datetime
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any

import cramjam
import httpx
from sigstore.errors import Error as SigstoreError
from sigstore.models import Bundle
from sigstore.verify import Verifier
from sigstore.verify import policy as sigstore_policy

from compose_api.registry.environments import UserBuilds

GITHUB_API = "https://api.github.com"
REGISTRY = "https://ghcr.io"
ACTIONS_ISSUER = "https://token.actions.githubusercontent.com"
SLSA_PROVENANCE_V1 = "https://slsa.dev/provenance/v1"
REVISION_LABEL = "org.opencontainers.image.revision"
# What requests to GitHub and the registry go through when set: the test seam, as `source_credentials.transport` is.
transport: httpx.AsyncBaseTransport | None = None

_DIGEST = re.compile(r"^(?P<repository>[^@\s]+)@sha256:(?P<hex>[0-9a-f]{64})$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_MANIFESTS = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
_INDEXES = {"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"}


class ProvenanceError(Exception):
    """The image is not one the environment's repository's CI is proven to have built: a 422, saying why."""


class ProvenanceUnavailableError(Exception):
    """GitHub, the registry or Sigstore could not be asked: a 502, and nothing is recorded."""


@dataclass(frozen=True)
class Provenance:
    """What an image's verified build provenance says: the repository and commit it was built from, the ref the
    workflow ran on, the workflow file, and the run (its URL)."""

    repository: str
    commit: str
    ref: str
    workflow: str
    run: str | None

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


def _verifier() -> Verifier:
    """A verifier with Sigstore's public-good trust root, refreshed through its TUF repository once a day."""
    return _verifier_of(datetime.datetime.now(datetime.UTC).date())


@lru_cache(maxsize=1)
def _verifier_of(day: datetime.date) -> Verifier:
    return Verifier.production()


def certificate_checks(
    repository: str, workflow: str, commit: str, ref: str
) -> list[sigstore_policy.VerificationPolicy]:
    """What the signing certificate must say, each checked on its own: GitHub Actions issued it, to a run on a
    GitHub-hosted runner, of ``repository``'s ``workflow`` at ``ref``, checked out at ``commit``."""
    return [
        sigstore_policy.OIDCIssuerV2(ACTIONS_ISSUER),
        sigstore_policy.OIDCRunnerEnvironment("github-hosted"),
        sigstore_policy.OIDCSourceRepositoryURI(f"https://github.com/{repository}"),
        sigstore_policy.OIDCSourceRepositoryDigest(commit),
        sigstore_policy.OIDCBuildConfigURI(f"https://github.com/{repository}/{workflow}@{ref}"),
    ]


def _statement(raw: bytes) -> dict[str, Any]:
    """The statement a bundle carries, before its signature is checked: what it claims to be, and the ref the
    certificate checks then pin. Nothing read here is trusted until the signature over these same bytes verifies."""
    payload = json.loads(raw)["dsseEnvelope"]["payload"]
    statement: dict[str, Any] = json.loads(base64.b64decode(payload))
    return statement


def verify_bundle(
    raw: bytes, verifier: Verifier, *, repository: str, workflow: str, commit: str, subject: str, digest: str
) -> Provenance:
    """The provenance a Sigstore bundle proves for ``subject@sha256:<digest>``: signed by GitHub Actions on a
    GitHub-hosted runner, for ``repository``'s ``workflow`` at ``commit``, as ``verifier``'s trust root has it.
    `ProvenanceError` otherwise."""
    try:
        claimed = _statement(raw)
        if claimed.get("predicateType") != SLSA_PROVENANCE_V1:
            raise ProvenanceError(f"its attestation is {claimed.get('predicateType')!r}, not SLSA build provenance")
        ref = str(claimed["predicate"]["buildDefinition"]["externalParameters"]["workflow"]["ref"])
        policy = sigstore_policy.AllOf(certificate_checks(repository, workflow, commit, ref))
        _, payload = verifier.verify_dsse(Bundle.from_json(raw), policy)
        statement = json.loads(payload)
        subjects = [s for s in statement.get("subject") or [] if isinstance(s, dict)]
        if not any(s.get("name") == subject and (s.get("digest") or {}).get("sha256") == digest for s in subjects):
            raise ProvenanceError(f"its build provenance is for other artifacts than {subject}@sha256:{digest}")
        run = statement["predicate"].get("runDetails", {}).get("metadata", {}).get("invocationId")
    except SigstoreError as e:
        raise ProvenanceError(f"its build provenance does not verify: {e}") from e
    except (KeyError, TypeError, ValueError, AttributeError) as e:  # not a bundle of a GitHub workflow's provenance
        raise ProvenanceError(f"its build provenance is not a GitHub Actions build's: {type(e).__name__}") from e
    return Provenance(repository, commit, ref, workflow, str(run) if run else None)


def _image(builds: UserBuilds, image: str) -> str:
    """The image's digest (64 hex), if it is by digest in the environment's own image repository."""
    match = _DIGEST.match(image)
    if match is None:
        raise ProvenanceError("a version's image is given by digest: <repository>@sha256:<64 hex>")
    if match["repository"] != builds.image:
        raise ProvenanceError(f"{match['repository']} is not this environment's image repository ({builds.image})")
    return match["hex"]


def _checked(body: bytes, digest: str, what: str) -> bytes:
    """``body``, if it is the content ``digest`` (sha256:<hex>) names: the registry's answer is checked, not trusted."""
    if f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
        raise ProvenanceError(f"the registry's {what} is not the content its digest names")
    return body


def _object(value: object, what: str) -> dict[str, Any]:
    """``value``, if it is a JSON object; TypeError (an answer of another shape) otherwise."""
    if not isinstance(value, dict):
        raise TypeError(f"{what} is not an object")
    return value


async def image_revision(client: httpx.AsyncClient, repository: str, digest: str) -> str:
    """The commit the image at ``repository@sha256:<digest>`` names in its revision label (for an index, its
    linux/amd64 image's), read anonymously from ghcr.io."""
    name = repository.removeprefix("ghcr.io/")
    token = await client.get(f"{REGISTRY}/token", params={"scope": f"repository:{name}:pull"})
    if token.status_code in (401, 403):
        raise ProvenanceError(f"{repository} cannot be read anonymously: only public images are accepted")
    token.raise_for_status()
    headers = {"Authorization": f"Bearer {_object(token.json(), 'the token answer')['token']}", "Accept": _MANIFESTS}

    async def manifest(reference: str) -> dict[str, Any]:
        answer = await client.get(f"{REGISTRY}/v2/{name}/manifests/{reference}", headers=headers)
        if answer.status_code == 404:
            raise ProvenanceError(f"{repository}@{reference} is not in the registry")
        answer.raise_for_status()
        return _object(json.loads(_checked(answer.content, reference, "manifest")), "a manifest")

    found = await manifest(f"sha256:{digest}")
    if found.get("mediaType") in _INDEXES:
        entries = [_object(m, "an index entry") for m in found.get("manifests") or []]
        platforms = [
            str(m["digest"])
            for m in entries
            if _object(m.get("platform") or {}, "a platform").get("os") == "linux"
            and (m.get("platform") or {}).get("architecture") == "amd64"
        ]
        if len(platforms) != 1:
            raise ProvenanceError(f"{repository}@sha256:{digest} has no single linux/amd64 image")
        found = await manifest(platforms[0])
    config_digest = str(_object(found.get("config") or {}, "a manifest's config").get("digest") or "")
    blob = await client.get(f"{REGISTRY}/v2/{name}/blobs/{config_digest}", headers=headers, follow_redirects=True)
    blob.raise_for_status()
    config = _object(json.loads(_checked(blob.content, config_digest, "image config")), "an image config")
    labels = _object(_object(config.get("config") or {}, "a config").get("Labels") or {}, "labels")
    revision = str(labels.get(REVISION_LABEL) or "")
    if not _COMMIT.match(revision):
        raise ProvenanceError(f"the image's {REVISION_LABEL} label is {revision!r}, not a full commit")
    return revision


async def attestation_bundles(client: httpx.AsyncClient, repository: str, digest: str) -> list[bytes]:
    """The build provenance bundles GitHub holds for the digest in ``repository``, as Sigstore bundle JSON (GitHub
    answers some inline and some as a snappy-compressed download, which is fetched only from an https URL)."""
    answer = await client.get(
        f"{GITHUB_API}/repos/{repository}/attestations/sha256:{digest}",
        params={"predicate_type": "provenance"},
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    if answer.status_code == 404:
        return []
    answer.raise_for_status()
    listed = _object(answer.json(), "the attestations answer").get("attestations") or []
    bundles = []
    for attestation in (_object(a, "an attestation") for a in listed):  # a non-list: TypeError too, as any odd shape
        if attestation.get("bundle"):
            bundles.append(json.dumps(attestation["bundle"]).encode())
        elif str(attestation.get("bundle_url") or "").startswith("https://"):
            download = await client.get(attestation["bundle_url"])
            download.raise_for_status()
            bundles.append(bytes(cramjam.snappy.decompress_raw(download.content)))
    return bundles


def _unavailable(e: Exception) -> str:
    """Which service could not be asked, and how, without the request's query, its headers or a redirect's target
    (the registry's are signed URLs)."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"{e.request.url.host} answered {e.response.status_code} to {e.request.method} {e.request.url.path}"
    if isinstance(e, httpx.RequestError):
        return f"{e.request.url.host} could not be reached ({type(e).__name__})"
    return type(e).__name__


async def verify_image(builds: UserBuilds, image: str) -> Provenance:
    """The provenance of ``image`` (``<builds.image>@sha256:<hex>``), proven by both its revision label and a build
    provenance attestation that verifies for that commit. `ProvenanceError` (422) when it is not proven,
    `ProvenanceUnavailableError` (502) when GitHub, the registry or Sigstore's trust root cannot be asked."""
    digest = _image(builds, image)
    try:
        async with httpx.AsyncClient(timeout=30, transport=transport) as client:
            commit = await image_revision(client, builds.image, digest)
            bundles = await attestation_bundles(client, builds.repository, digest)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ProvenanceUnavailableError(f"GitHub or the registry could not be asked: {_unavailable(e)}") from e
    except (KeyError, TypeError, ValueError, cramjam.DecompressionError) as e:  # never the answer itself
        raise ProvenanceUnavailableError(f"GitHub or the registry answered in another shape: {type(e).__name__}") from e
    if not bundles:
        raise ProvenanceError(f"{builds.repository} has no build provenance for {image}")
    try:
        verifier = await asyncio.to_thread(_verifier)
    except SigstoreError as e:  # its TUF repository could not be read
        raise ProvenanceUnavailableError(f"Sigstore's trust root could not be fetched: {type(e).__name__}") from e
    reasons = []
    for raw in bundles:
        try:
            return await asyncio.to_thread(
                verify_bundle,
                raw,
                verifier,
                repository=builds.repository,
                workflow=builds.workflow,
                commit=commit,
                subject=builds.image,
                digest=digest,
            )
        except ProvenanceError as e:
            reasons.append(str(e))
    raise ProvenanceError(f"no build provenance of {image} names commit {commit}: {'; '.join(sorted(set(reasons)))}")
