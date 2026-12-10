"""Whether an image is its repository's CI build of a commit (compose_api/environments/provenance.py), checked against
real answers: GitHub's signed build provenance of its own CLI and of uv's image, and ghcr.io's manifests and configs of
uv's and viva-biogears' images, byte for byte (tests/fixtures/resources/provenance/README.md). The signatures are
verified by sigstore-python for real; only the network is replaced: GitHub and ghcr.io by those captured answers, and
Sigstore's TUF repository, which the service reads the current trust root from, by the trust root sigstore-python
ships."""

import base64
import datetime
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sigstore.errors import TUFError, VerificationError
from sigstore.models import Bundle, TrustedRoot
from sigstore.verify import Verifier
from sigstore.verify.policy import (
    OIDCBuildConfigURI,
    OIDCIssuerV2,
    OIDCRunnerEnvironment,
    OIDCSourceRepositoryDigest,
    OIDCSourceRepositoryURI,
)

from compose_api.environments import provenance
from compose_api.environments.provenance import Provenance, ProvenanceError, ProvenanceUnavailableError
from compose_api.registry.environments import EnvironmentSpec, UserBuilds, load_environments

RESOURCES = Path(__file__).parent.parent / "fixtures" / "resources" / "provenance"

# gh 2.106.0's linux amd64 tarball and the build that made it
CLI = {
    "repository": "cli/cli",
    "workflow": ".github/workflows/deployment.yml",
    "commit": "529111a21612ff1e29dc45e567a157df24e0e243",
    "subject": "gh_2.106.0_linux_amd64.tar.gz",
    "digest": "a476449fa9625413c54a3734eded62e9e480e49f421ff08e7f3b3879c059a033",
}
CLI_RUN = "https://github.com/cli/cli/actions/runs/45714863374/attempts/1"

# uv's image (an index), the linux/amd64 image in it, and the build that made them
UV = UserBuilds(repository="astral-sh/uv", workflow=".github/workflows/release.yml", image="ghcr.io/astral-sh/uv")
UV_INDEX = "9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb"
UV_AMD64 = "aa68833df3c4719948a57565dc7e2e7c536acd1dd63145ebc4ffbfb721c82116"
UV_CONFIG = "a0a68b7ac20b7f172d663d614710a59edc5e576b1ff197dc562ac5d730add428"
UV_COMMIT = "093e301bd35d6fa65f4d3498389c8b13478cdd72"
UV_IMAGE = f"{UV.image}@sha256:{UV_INDEX}"
UV_PROVENANCE = Provenance(
    "astral-sh/uv",
    UV_COMMIT,
    "refs/heads/main",
    UV.workflow,
    "https://github.com/astral-sh/uv/actions/runs/46750285120/attempts/1",
)

# viva-biogears' image, built before its workflow attested its builds
BIOGEARS = UserBuilds(
    repository="vivarium-collective/viva-biogears", image="ghcr.io/vivarium-collective/viva-biogears-compose"
)
BIOGEARS_DIGEST = "f40c0b2b9f9ffeca859d70c7221a3c98535d00f7bf133a4d6af7d905c7db813c"
BIOGEARS_CONFIG = "d93a686d9cbd3f7446a9222b7ec2a437146302324403b3403fca9470e161a66b"
BIOGEARS_IMAGE = f"{BIOGEARS.image}@sha256:{BIOGEARS_DIGEST}"

# viva-biogears' image from its workflow's first attested build: a manual run on a branch (vivarium-collective/
# viva-biogears#27), as vivarium-workbench's "Commit and build" starts one
BIOGEARS_ATTESTED = "4181e694505bbeafd6b72b0a31a394067dea53be49deedcfc6791cee155bab83"
BIOGEARS_ATTESTED_CONFIG = "969aed291487fb465226b37c9901f404ddb4ac779569566b60817a80f5c41188"
BIOGEARS_ATTESTED_IMAGE = f"{BIOGEARS.image}@sha256:{BIOGEARS_ATTESTED}"
BIOGEARS_PROVENANCE = Provenance(
    "vivarium-collective/viva-biogears",
    "78e1e46153afa12d23fc634ddc0a1810e0401a73",
    "refs/heads/feat/compose-image-on-dispatch",
    ".github/workflows/compose-image.yml",
    "https://github.com/vivarium-collective/viva-biogears/actions/runs/46899475891/attempts/1",
)


def _read(name: str) -> bytes:
    return (RESOURCES / name).read_bytes()


@cache
def bundled_trust_root() -> Verifier:
    """Sigstore's public-good trust root as sigstore-python 4.6.0 ships it, pinned here (the fixtures' README), read
    from that file alone: no network, and no cache a machine kept from an earlier run."""
    return Verifier(trusted_root=TrustedRoot.from_file(str(RESOURCES / "sigstore-trusted-root.json")))


_DAILY = provenance._verifier_of  # the service's own, before the fixture below replaces it


@pytest.fixture(autouse=True)
def trust_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service's verifier, with the trust root sigstore-python ships instead of the one Sigstore serves today."""
    monkeypatch.setattr(provenance, "_verifier_of", lambda day: bundled_trust_root())


Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


@dataclass
class Served:
    """GitHub and ghcr.io, answering from the captured files: each ``host + path`` its answer; anything else is a 404.
    ``asked`` is every request, in order."""

    answers: dict[str, Answer] = field(default_factory=dict)
    asked: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        answer = self.answers.get(f"{request.url.host}{request.url.path}")
        if answer is None:
            return httpx.Response(404, json={"errors": [{"code": "NOT_FOUND"}]})
        return answer(request) if callable(answer) else answer

    def registry(self, name: str, blobs: dict[str, bytes], manifests: dict[str, bytes]) -> None:
        """ghcr.io for ``name``: an anonymous token, its manifests by digest, and its blobs behind a redirect to
        GitHub's blob host, as ghcr.io answers."""
        self.answers["ghcr.io/token"] = httpx.Response(200, json={"token": "anonymous"})
        for digest, body in manifests.items():
            self.answers[f"ghcr.io/v2/{name}/manifests/sha256:{digest}"] = httpx.Response(200, content=body)
        for digest, body in blobs.items():
            stored = f"https://pkg-containers.githubusercontent.com/ghcr1/blobs/sha256:{digest}"
            self.answers[f"ghcr.io/v2/{name}/blobs/sha256:{digest}"] = httpx.Response(307, headers={"location": stored})
            self.answers[f"pkg-containers.githubusercontent.com/ghcr1/blobs/sha256:{digest}"] = httpx.Response(
                200, content=body
            )

    def attestations(self, repository: str, digest: str, answer: Answer) -> None:
        self.answers[f"api.github.com/repos/{repository}/attestations/sha256:{digest}"] = answer


def uv_served() -> Served:
    served = Served()
    served.registry(
        "astral-sh/uv",
        blobs={UV_CONFIG: _read("uv-config-a0a68b7a.json")},
        manifests={UV_INDEX: _read("uv-index-9a080616.json"), UV_AMD64: _read("uv-manifest-aa68833d.json")},
    )
    served.attestations("astral-sh/uv", UV_INDEX, httpx.Response(200, content=_read("uv-attestations-9a080616.json")))
    return served


def biogears_served() -> Served:
    served = Served()
    served.registry(
        "vivarium-collective/viva-biogears-compose",
        blobs={
            BIOGEARS_CONFIG: _read("viva-biogears-config-d93a686d.json"),
            BIOGEARS_ATTESTED_CONFIG: _read("viva-biogears-config-969aed29.json"),
        },
        manifests={
            BIOGEARS_DIGEST: _read("viva-biogears-manifest-f40c0b2b.json"),
            BIOGEARS_ATTESTED: _read("viva-biogears-manifest-4181e694.json"),
        },
    )
    gone = httpx.Response(404, content=_read("viva-biogears-attestations-f40c0b2b.json"))
    served.attestations("vivarium-collective/viva-biogears", BIOGEARS_DIGEST, gone)
    attested = httpx.Response(200, content=_read("viva-biogears-attestations-4181e694.json"))
    served.attestations("vivarium-collective/viva-biogears", BIOGEARS_ATTESTED, attested)
    return served


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Served], Served]]:
    """Answer the code's requests from ``Served`` (provenance.transport, its test seam)."""

    def use(served: Served) -> Served:
        monkeypatch.setattr(provenance, "transport", httpx.MockTransport(served.handle))
        return served

    yield use


def _client(served: Served) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(served.handle))


# --- a signed build provenance -------------------------------------------------------------------------------------


def test_a_real_github_build_provenance_verifies_and_says_what_was_built() -> None:
    proven = provenance.verify_bundle(_read("cli-cli-provenance.sigstore.json"), bundled_trust_root(), **CLI)
    assert proven == Provenance(CLI["repository"], CLI["commit"], "refs/heads/trunk", CLI["workflow"], CLI_RUN)
    assert proven.as_json() == {
        "repository": "cli/cli",
        "commit": CLI["commit"],
        "ref": "refs/heads/trunk",
        "workflow": CLI["workflow"],
        "run": CLI_RUN,
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"commit": "0" * 40}, "does not verify"),  # built from another commit
        ({"repository": "cli/go-gh"}, "does not verify"),  # by another repository's CI
        ({"workflow": ".github/workflows/lint.yml"}, "does not verify"),  # by another of its workflows
        # an artifact the statement names, at another artifact's digest
        ({"subject": "gh_2.106.0_linux_arm64.tar.gz"}, "for other artifacts"),
        ({"digest": "0" * 64}, "for other artifacts"),  # an artifact it does not name
    ],
)
def test_a_build_provenance_proves_nothing_about_another_build(change: dict[str, str], reason: str) -> None:
    with pytest.raises(ProvenanceError, match=reason):
        provenance.verify_bundle(_read("cli-cli-provenance.sigstore.json"), bundled_trust_root(), **(CLI | change))


def test_a_statement_changed_after_it_was_signed_does_not_verify() -> None:
    """The subject's digest replaced with another artifact's: the statement says what was wanted, the signature
    refuses it."""
    bundle = json.loads(_read("cli-cli-provenance.sigstore.json"))
    statement = json.loads(base64.b64decode(bundle["dsseEnvelope"]["payload"]))
    other = "0" * 64
    for subject in statement["subject"]:
        if subject["name"] == CLI["subject"]:
            subject["digest"]["sha256"] = other
    bundle["dsseEnvelope"]["payload"] = base64.b64encode(json.dumps(statement).encode()).decode()
    with pytest.raises(ProvenanceError, match="does not verify"):
        provenance.verify_bundle(json.dumps(bundle).encode(), bundled_trust_root(), **(CLI | {"digest": other}))


def test_a_release_attestation_is_not_build_provenance() -> None:
    """A statement of another kind, signed by the same build, is refused for what it is, before its signature is
    looked at."""
    release = "its attestation is 'https://in-toto.io/attestation/release/v0.2', not SLSA build provenance"
    with pytest.raises(ProvenanceError, match=re.escape(release)):
        provenance.verify_bundle(_read("cli-cli-release.sigstore.json"), bundled_trust_root(), **CLI)


def _cli_certificate() -> Any:
    return Bundle.from_json(_read("cli-cli-provenance.sigstore.json")).signing_certificate


def test_the_signing_certificate_is_checked_for_issuer_runner_repository_commit_and_workflow() -> None:
    checks = provenance.certificate_checks(CLI["repository"], CLI["workflow"], CLI["commit"], "refs/heads/trunk")
    assert [type(c) for c in checks] == [
        OIDCIssuerV2,
        OIDCRunnerEnvironment,
        OIDCSourceRepositoryURI,
        OIDCSourceRepositoryDigest,
        OIDCBuildConfigURI,
    ]
    for check in checks:  # each holds for the real certificate
        check.verify(_cli_certificate())


@pytest.mark.parametrize(
    ("change", "refusing"),
    [
        ({"repository": "cli/go-gh"}, {OIDCSourceRepositoryURI, OIDCBuildConfigURI}),
        ({"commit": "0" * 40}, {OIDCSourceRepositoryDigest}),
        ({"workflow": ".github/workflows/lint.yml"}, {OIDCBuildConfigURI}),
        ({"ref": "refs/heads/other"}, {OIDCBuildConfigURI}),  # the workflow file as it stood on another branch
    ],
)
def test_each_certificate_check_refuses_another_value(change: dict[str, str], refusing: set[type]) -> None:
    given = {"repository": CLI["repository"], "workflow": CLI["workflow"], "commit": CLI["commit"]}
    given |= {"ref": "refs/heads/trunk"} | change
    refused = set()
    for check in provenance.certificate_checks(**given):
        try:
            check.verify(_cli_certificate())
        except VerificationError:
            refused.add(type(check))
    assert refused == refusing


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"not json", "not a GitHub Actions build's: JSONDecodeError"),
        (b"{}", "not a GitHub Actions build's: KeyError"),
        (b'{"dsseEnvelope": {"payload": "e30="}}', "its attestation is None, not SLSA build provenance"),  # {}
        (b'{"dsseEnvelope": {"payload": "WzFd"}}', "not a GitHub Actions build's: AttributeError"),  # [1]
    ],
)
def test_an_answer_that_is_not_a_bundle_is_refused(raw: bytes, reason: str) -> None:
    with pytest.raises(ProvenanceError, match=re.escape(reason)):
        provenance.verify_bundle(raw, bundled_trust_root(), **CLI)


# --- GitHub's attestations ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_attestation_answered_inline_is_the_bundle_itself() -> None:
    async with _client(uv_served()) as client:
        bundles = await provenance.attestation_bundles(client, UV.repository, UV_INDEX)
    assert len(bundles) == 1
    proven = provenance.verify_bundle(
        bundles[0],
        bundled_trust_root(),
        repository=UV.repository,
        workflow=UV.workflow,
        commit=UV_COMMIT,
        subject=UV.image,
        digest=UV_INDEX,
    )
    assert proven == UV_PROVENANCE


@pytest.mark.asyncio
async def test_an_attestation_answered_as_a_download_is_decompressed() -> None:
    """GitHub answered gh's attestation with no bundle, only a URL to a snappy-compressed one."""
    listed = json.loads(_read("cli-cli-attestations.json"))
    assert listed["attestations"][0]["bundle"] is None
    url = httpx.URL(listed["attestations"][0]["bundle_url"])
    served = Served()
    served.attestations(
        CLI["repository"], CLI["digest"], httpx.Response(200, content=_read("cli-cli-attestations.json"))
    )
    served.answers[f"{url.host}{url.path}"] = httpx.Response(200, content=_read("cli-cli-provenance.sigstore.json.sn"))
    async with _client(served) as client:
        bundles = await provenance.attestation_bundles(client, CLI["repository"], CLI["digest"])
    assert bundles == [_read("cli-cli-provenance.sigstore.json")]
    assert served.asked[0].url.params["predicate_type"] == "provenance"  # build provenance only, not release statements


def test_no_capture_keeps_a_signed_download_link() -> None:
    """A bundle_url's query is a read link GitHub signed for whoever asked (the fixtures' README): captures drop it."""
    links = [
        (listing.name, httpx.URL(attestation["bundle_url"]))
        for listing in sorted(RESOURCES.glob("*attestations*.json"))
        for attestation in json.loads(listing.read_bytes()).get("attestations", [])  # a 404's body has none
    ]
    assert len(links) == 3  # gh's, uv's and viva-biogears'
    for name, url in links:
        assert (url.scheme, url.query) == ("https", b""), name


@pytest.mark.asyncio
async def test_a_download_is_fetched_only_over_https() -> None:
    listed = {"attestations": [{"bundle": None, "bundle_url": "http://tmaproduction.blob.core.windows.net/a/b"}]}
    served = Served()
    served.attestations(CLI["repository"], CLI["digest"], httpx.Response(200, json=listed))
    async with _client(served) as client:
        assert await provenance.attestation_bundles(client, CLI["repository"], CLI["digest"]) == []
    assert [r.url.host for r in served.asked] == ["api.github.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [[], {"attestations": {"bundle": {}}}, {"attestations": ["a string"]}],
    ids=["a list", "attestations not a list", "an attestation not an object"],
)
async def test_an_attestations_answer_of_another_shape_is_refused(answer: object) -> None:
    served = Served()
    served.attestations(CLI["repository"], CLI["digest"], httpx.Response(200, json=answer))
    async with _client(served) as client:
        with pytest.raises(TypeError):
            await provenance.attestation_bundles(client, CLI["repository"], CLI["digest"])


@pytest.mark.asyncio
async def test_no_attestations_is_no_bundles_and_githubs_failure_is_raised() -> None:
    async with _client(biogears_served()) as client:
        assert await provenance.attestation_bundles(client, BIOGEARS.repository, BIOGEARS_DIGEST) == []
    failing = Served()
    failing.attestations(CLI["repository"], CLI["digest"], httpx.Response(503))
    async with _client(failing) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await provenance.attestation_bundles(client, CLI["repository"], CLI["digest"])


# --- an image's revision label ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_index_names_the_commit_its_linux_amd64_image_is_labelled_with() -> None:
    served = uv_served()
    async with _client(served) as client:
        assert await provenance.image_revision(client, UV.image, UV_INDEX) == UV_COMMIT
    assert served.asked[0].url.params["scope"] == "repository:astral-sh/uv:pull"
    assert all(r.headers.get("authorization") == "Bearer anonymous" for r in served.asked[1:3])


@pytest.mark.asyncio
async def test_an_image_names_the_commit_it_is_labelled_with() -> None:
    async with _client(biogears_served()) as client:
        revision = await provenance.image_revision(client, BIOGEARS.image, BIOGEARS_DIGEST)
    assert revision == "fe771848f25b54fd154f6569ebed5036b9b7b3e7"


@pytest.mark.asyncio
async def test_what_the_registry_answers_is_checked_against_its_digest() -> None:
    served = uv_served()
    tampered = json.loads(_read("uv-manifest-aa68833d.json"))
    tampered["config"]["digest"] = f"sha256:{'0' * 64}"
    served.answers[f"ghcr.io/v2/astral-sh/uv/manifests/sha256:{UV_AMD64}"] = httpx.Response(
        200, content=json.dumps(tampered).encode()
    )
    async with _client(served) as client:
        with pytest.raises(ProvenanceError, match="manifest is not the content its digest names"):
            await provenance.image_revision(client, UV.image, UV_INDEX)

    served = uv_served()
    config = json.loads(_read("uv-config-a0a68b7a.json"))
    config["config"]["Labels"][provenance.REVISION_LABEL] = "0" * 40
    stored = f"pkg-containers.githubusercontent.com/ghcr1/blobs/sha256:{UV_CONFIG}"
    served.answers[stored] = httpx.Response(200, content=json.dumps(config).encode())
    async with _client(served) as client:
        with pytest.raises(ProvenanceError, match="image config is not the content its digest names"):
            await provenance.image_revision(client, UV.image, UV_INDEX)


def _index_of(manifests: list[dict[str, Any]], served: Served) -> str:
    """An index of ``manifests``, served by its digest; that digest."""
    body = json.dumps({
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": manifests,
    })
    digest = hashlib.sha256(body.encode()).hexdigest()
    served.answers[f"ghcr.io/v2/astral-sh/uv/manifests/sha256:{digest}"] = httpx.Response(200, content=body.encode())
    return digest


@pytest.mark.asyncio
async def test_an_index_without_a_single_linux_amd64_image_names_no_commit() -> None:
    served = uv_served()
    listed = json.loads(_read("uv-index-9a080616.json"))["manifests"]
    arm64 = [m for m in listed if m.get("platform", {}).get("architecture") == "arm64"]
    amd64 = [m for m in listed if m.get("platform", {}).get("architecture") == "amd64"]
    for manifests in (arm64, amd64 + amd64):
        digest = _index_of(manifests, served)
        async with _client(served) as client:
            with pytest.raises(ProvenanceError, match="no single linux/amd64 image"):
                await provenance.image_revision(client, UV.image, digest)


@pytest.mark.asyncio
async def test_an_image_without_a_full_commit_in_its_label_names_none() -> None:
    """The label must be the full commit the policy pins: a short one, a tag, or none is refused."""
    served = uv_served()
    config = json.loads(_read("uv-config-a0a68b7a.json"))
    for label in ("093e301", "v0.13.12", None):
        labels = config["config"]["Labels"]
        if label is None:
            labels.pop(provenance.REVISION_LABEL, None)
        else:
            labels[provenance.REVISION_LABEL] = label
        body = json.dumps(config).encode()
        digest = hashlib.sha256(body).hexdigest()
        manifest = json.loads(_read("uv-manifest-aa68833d.json"))
        manifest["config"]["digest"] = f"sha256:{digest}"
        manifest_body = json.dumps(manifest).encode()
        manifest_digest = hashlib.sha256(manifest_body).hexdigest()
        served.registry("astral-sh/uv", blobs={digest: body}, manifests={manifest_digest: manifest_body})
        async with _client(served) as client:
            with pytest.raises(ProvenanceError, match="not a full commit"):
                await provenance.image_revision(client, UV.image, manifest_digest)


@pytest.mark.asyncio
async def test_an_image_that_is_not_public_or_not_there_is_refused() -> None:
    private = Served()
    private.answers["ghcr.io/token"] = httpx.Response(403, json={"errors": [{"code": "DENIED"}]})
    async with _client(private) as client:
        with pytest.raises(ProvenanceError, match="cannot be read anonymously"):
            await provenance.image_revision(client, UV.image, UV_INDEX)
    async with _client(uv_served()) as client:
        with pytest.raises(ProvenanceError, match="is not in the registry"):
            await provenance.image_revision(client, UV.image, "0" * 64)


# --- both together ------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_image_its_repositorys_ci_built_and_attested_is_proven(serve: Callable[[Served], Served]) -> None:
    """uv's image, start to finish: its index's linux/amd64 config names the commit, and the signed provenance of the
    index's digest verifies for that commit, that repository and that workflow."""
    serve(uv_served())
    assert await provenance.verify_image(UV, UV_IMAGE) == UV_PROVENANCE


@pytest.mark.asyncio
async def test_viva_biogears_image_its_ci_built_on_a_branch_is_proven(serve: Callable[[Served], Served]) -> None:
    """viva-biogears as environments.yaml declares its user builds, and an image of a branch's commit its
    compose-image workflow built, labelled and attested (a single-platform Docker manifest, unlike uv's index)."""
    declared = next(e for e in load_environments().environments if e.name == "viva-biogears").user_builds
    assert declared == BIOGEARS
    serve(biogears_served())
    assert await provenance.verify_image(declared, BIOGEARS_ATTESTED_IMAGE) == BIOGEARS_PROVENANCE


@pytest.mark.asyncio
async def test_an_image_is_not_proven_by_another_workflow_or_without_an_attestation(
    serve: Callable[[Served], Served],
) -> None:
    serve(uv_served())
    # the attesting step is in the reusable workflow release.yml calls: the workflow that ran is release.yml
    reusable = UV.model_copy(update={"workflow": ".github/workflows/publish-docker-image.yml"})
    with pytest.raises(ProvenanceError, match=f"names commit {UV_COMMIT}: its build provenance does not verify"):
        await provenance.verify_image(reusable, UV_IMAGE)
    serve(biogears_served())
    with pytest.raises(ProvenanceError, match="has no build provenance"):
        await provenance.verify_image(BIOGEARS, BIOGEARS_IMAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
async def test_each_attestation_is_tried_until_one_proves_the_image(
    serve: Callable[[Served], Served], first: bool
) -> None:
    """GitHub can hold several attestations for a digest: one that is not this image's does not hide one that is."""
    served = serve(uv_served())
    uv = json.loads(_read("uv-attestations-9a080616.json"))["attestations"][0]
    other = {"bundle": json.loads(_read("cli-cli-provenance.sigstore.json"))}  # gh's, a real one, for other artifacts
    listed = {"attestations": [uv, other] if first else [other, uv]}
    served.attestations("astral-sh/uv", UV_INDEX, httpx.Response(200, json=listed))
    assert await provenance.verify_image(UV, UV_IMAGE) == UV_PROVENANCE
    served.attestations("astral-sh/uv", UV_INDEX, httpx.Response(200, json={"attestations": [other, other]}))
    with pytest.raises(ProvenanceError, match=f"no build provenance of {UV_IMAGE} names commit {UV_COMMIT}"):
        await provenance.verify_image(UV, UV_IMAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image", "reason"),
    [
        (f"{UV.image}:latest", "given by digest"),
        (f"ghcr.io/astral-sh/uv-other@sha256:{UV_INDEX}", "is not this environment's image repository"),
        (f"docker.io/astral-sh/uv@sha256:{UV_INDEX}", "is not this environment's image repository"),
    ],
)
async def test_only_an_image_by_digest_in_the_environments_repository_is_looked_at(
    serve: Callable[[Served], Served], image: str, reason: str
) -> None:
    served = serve(uv_served())
    with pytest.raises(ProvenanceError, match=reason):
        await provenance.verify_image(UV, image)
    assert served.asked == []  # refused before anything is asked


@pytest.mark.asyncio
async def test_githubs_or_the_registrys_failure_is_unavailable_not_unproven(serve: Callable[[Served], Served]) -> None:
    served = serve(uv_served())
    served.attestations("astral-sh/uv", UV_INDEX, httpx.Response(502))
    with pytest.raises(ProvenanceUnavailableError, match="could not be asked"):
        await provenance.verify_image(UV, UV_IMAGE)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    served = serve(uv_served())
    served.answers["ghcr.io/token"] = unreachable
    with pytest.raises(ProvenanceUnavailableError, match="could not be asked"):
        await provenance.verify_image(UV, UV_IMAGE)

    served = serve(uv_served())
    served.answers["ghcr.io/token"] = httpx.Response(200, json={"no": "token"})
    with pytest.raises(ProvenanceUnavailableError, match="another shape: KeyError"):
        await provenance.verify_image(UV, UV_IMAGE)

    served = serve(uv_served())
    served.answers["ghcr.io/token"] = httpx.Response(200, json=["a list"])
    with pytest.raises(ProvenanceUnavailableError, match="another shape: TypeError"):
        await provenance.verify_image(UV, UV_IMAGE)

    served = serve(uv_served())  # GitHub's answer says which service, never its signed URLs
    served.answers["ghcr.io/token"] = httpx.Response(
        503, request=httpx.Request("GET", "https://ghcr.io/token?scope=secret-scope&sig=abc")
    )
    with pytest.raises(ProvenanceUnavailableError) as unavailable:
        await provenance.verify_image(UV, UV_IMAGE)
    assert str(unavailable.value) == "GitHub or the registry could not be asked: ghcr.io answered 503 to GET /token"

    served = serve(uv_served())  # a download that is not snappy: GitHub's answer, not the image, is wrong
    listed = {"attestations": [{"bundle": None, "bundle_url": "https://tmaproduction.blob.core.windows.net/a/b"}]}
    served.attestations("astral-sh/uv", UV_INDEX, httpx.Response(200, json=listed))
    served.answers["tmaproduction.blob.core.windows.net/a/b"] = httpx.Response(200, content=b"\xff" * 16)
    with pytest.raises(ProvenanceUnavailableError, match="another shape: DecompressionError"):
        await provenance.verify_image(UV, UV_IMAGE)


@pytest.mark.asyncio
async def test_a_trust_root_that_cannot_be_fetched_is_unavailable_not_unproven(
    serve: Callable[[Served], Served], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(day: datetime.date) -> Verifier:
        raise TUFError("Failed to refresh TUF metadata")

    serve(uv_served())
    monkeypatch.setattr(provenance, "_verifier_of", unreachable)
    with pytest.raises(ProvenanceUnavailableError, match="trust root could not be fetched"):
        await provenance.verify_image(UV, UV_IMAGE)


def test_the_trust_root_is_sigstores_current_one_fetched_once_a_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sigstore's own TUF repository, not the copy sigstore-python ships, so that a key rotation reaches the service
    without an upgrade; at most once a day per process."""
    made: list[dict[str, Any]] = []
    verifier = bundled_trust_root()

    def production(**kwargs: Any) -> Verifier:
        made.append(kwargs)
        return verifier

    monkeypatch.setattr(Verifier, "production", production)
    monkeypatch.setattr(provenance, "_verifier_of", _DAILY)
    _DAILY.cache_clear()
    try:
        today = datetime.datetime.now(datetime.UTC).date()
        assert provenance._verifier() is provenance._verifier()
        assert made == [{}]  # online: Verifier.production's own default
        _DAILY(today + datetime.timedelta(days=1))
        assert made == [{}, {}]
    finally:
        _DAILY.cache_clear()


def test_user_builds_are_declared_only_on_an_environment_of_images() -> None:
    declared = {"name": "x", "python": ["3.12"], "user_builds": UV.model_dump()}
    assert EnvironmentSpec.model_validate(declared | {"kind": "prebuilt"}).user_builds == UV
    with pytest.raises(ValidationError, match="only a prebuilt environment's versions are images"):
        EnvironmentSpec.model_validate(declared | {"kind": "shared"})
