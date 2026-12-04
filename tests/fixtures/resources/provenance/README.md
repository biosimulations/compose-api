# Build provenance fixtures

Real answers from GitHub and ghcr.io, captured on 2026-12-02, byte for byte, for
`tests/environments/test_provenance.py` and `tests/environments/test_user_versions.py`
(`compose_api/environments/provenance.py`). The signature checks run sigstore-python
against these bytes for real; nothing here is a signature a test made up.

**Do not reformat them** (pre-commit leaves this directory alone). An image manifest or
config is named by the sha256 of its exact bytes, and the code checks that before it reads
one; a signed bundle's statement is signed over its exact payload.

One change from what GitHub answered: each attestation list's `bundle_url` keeps its host and
path but not its query. GitHub signs that query for whoever asks (an Azure shared access
signature: read access to that one blob, for about an hour), so secret scanners rightly flag it,
and the tests route a download by host and path alone. Nothing signs the list itself; each
bundle in it is signed over its own payload, so removing the query changes no signature.
`test_no_capture_keeps_a_signed_download_link` holds every capture to this.

## A real signed build provenance: GitHub's own CLI

GitHub signs the build provenance of its `gh` releases with `actions/attest` (v4.2.2 in
`deployment.yml` at that commit), the step a workspace's `compose-image.yml` uses.

| File | What it is |
|---|---|
| `cli-cli-attestations.json` | `GET https://api.github.com/repos/cli/cli/attestations/sha256:a476449fa9625413c54a3734eded62e9e480e49f421ff08e7f3b3879c059a033?predicate_type=provenance`: the attestation list for `gh_2.106.0_linux_amd64.tar.gz`. Its `bundle` is null: GitHub answers with a `bundle_url` to download instead. |
| `cli-cli-provenance.sigstore.json.sn` | That `bundle_url`'s download: the Sigstore bundle, snappy-compressed (raw, no framing). |
| `cli-cli-provenance.sigstore.json` | The same bundle, decompressed. SLSA provenance v1, 21 subjects, signed for `.github/workflows/deployment.yml` of `cli/cli` at `529111a21612ff1e29dc45e567a157df24e0e243`, ref `refs/heads/trunk`, run `https://github.com/cli/cli/actions/runs/45714863374/attempts/1`. |
| `cli-cli-release.sigstore.json` | Another attestation of the same release, a *release* statement (`https://in-toto.io/attestation/release/v0.2`), not build provenance: what the code must refuse as one. |

## A real attested image: uv's

`ghcr.io/astral-sh/uv@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb`
(`latest` on 2026-12-02, 0.13.12): a public multi-platform image whose build provenance
GitHub signed, the whole path a user version takes, from start to finish.

| File | What it is |
|---|---|
| `uv-index-9a080616.json` | Its OCI image index, read anonymously from ghcr.io; sha256 of the file is that digest. |
| `uv-manifest-aa68833d.json` | The index's linux/amd64 manifest, `sha256:aa68833df3c4719948a57565dc7e2e7c536acd1dd63145ebc4ffbfb721c82116`. |
| `uv-config-a0a68b7a.json` | That manifest's config, `sha256:a0a68b7ac20b7f172d663d614710a59edc5e576b1ff197dc562ac5d730add428`; `org.opencontainers.image.revision` is `093e301bd35d6fa65f4d3498389c8b13478cdd72`. |
| `uv-attestations-9a080616.json` | `GET https://api.github.com/repos/astral-sh/uv/attestations/sha256:9a080616…?predicate_type=provenance`: one attestation, its bundle inline. SLSA provenance v1, subject `ghcr.io/astral-sh/uv` at the index digest, signed for `.github/workflows/release.yml` of `astral-sh/uv` at `093e301b…`, ref `refs/heads/main`, run `https://github.com/astral-sh/uv/actions/runs/46750285120/attempts/1` (the attesting step is in the reusable `publish-docker-image.yml` it calls). |

## A real image with no provenance yet: viva-biogears

`ghcr.io/vivarium-collective/viva-biogears-compose@sha256:f40c0b2b9f9ffeca859d70c7221a3c98535d00f7bf133a4d6af7d905c7db813c`,
built by viva-biogears' `compose-image.yml` before it attested its builds.

| File | What it is |
|---|---|
| `viva-biogears-manifest-f40c0b2b.json` | Its manifest (Docker v2), read anonymously from `https://ghcr.io/v2/vivarium-collective/viva-biogears-compose/manifests/sha256:f40c0b2b…`; sha256 of the file is that digest. |
| `viva-biogears-config-d93a686d.json` | Its config blob, `sha256:d93a686d9cbd3f7446a9222b7ec2a437146302324403b3403fca9470e161a66b`; `org.opencontainers.image.revision` is `fe771848f25b54fd154f6569ebed5036b9b7b3e7`. |
| `viva-biogears-attestations-f40c0b2b.json` | `GET https://api.github.com/repos/vivarium-collective/viva-biogears/attestations/sha256:f40c0b2b…?predicate_type=provenance`: GitHub's 404 body, no attestations. |

## A real attested image of a branch's commit: viva-biogears'

`ghcr.io/vivarium-collective/viva-biogears-compose@sha256:4181e694505bbeafd6b72b0a31a394067dea53be49deedcfc6791cee155bab83`,
built, labelled and attested by viva-biogears' `compose-image.yml` in a manual run on the branch
`feat/compose-image-on-dispatch` (vivarium-collective/viva-biogears#27, commit
`78e1e46153afa12d23fc634ddc0a1810e0401a73`, run `https://github.com/vivarium-collective/viva-biogears/actions/runs/46899475891`),
captured on 2026-12-02 the way the service reads them (anonymously). `gh attestation verify` agrees: SLSA provenance
v1, that commit, `compose-image.yml@refs/heads/feat/compose-image-on-dispatch`, a GitHub-hosted runner.

| File | What it is |
|---|---|
| `viva-biogears-manifest-4181e694.json` | Its manifest (Docker v2, a single platform); sha256 of the file is that digest. |
| `viva-biogears-config-969aed29.json` | Its config blob, `sha256:969aed291487fb465226b37c9901f404ddb4ac779569566b60817a80f5c41188`; `org.opencontainers.image.revision` is `78e1e46153afa12d23fc634ddc0a1810e0401a73`. |
| `viva-biogears-attestations-4181e694.json` | `GET https://api.github.com/repos/vivarium-collective/viva-biogears/attestations/sha256:4181e694…?predicate_type=provenance`: one attestation, its bundle inline (and a `bundle_url`). |

## Sigstore's trust root

| File | What it is |
|---|---|
| `sigstore-trusted-root.json` | Sigstore's public-good trust root (Fulcio's certificate authorities, Rekor's and the CT logs' keys) as sigstore-python 4.6.0 ships it: `sigstore/_store/https%3A%2F%2Ftuf-repo-cdn.sigstore.dev/trusted_root.json` in its wheel, sha256 `6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66`. |

The service reads the current one from Sigstore's TUF repository (`provenance._verifier_of`); the tests read this copy
alone, so they need no network and no cache a machine kept from an earlier run, and every bundle above verifies
against it. A newer sigstore-python ships a newer one: copy it here when a refreshed bundle needs it.

## Refreshing them

```bash
digest=a476449fa9625413c54a3734eded62e9e480e49f421ff08e7f3b3879c059a033
gh api "repos/cli/cli/attestations/sha256:$digest?predicate_type=provenance" > cli-cli-attestations.json
curl -sL "$(jq -r '.attestations[0].bundle_url' cli-cli-attestations.json)" -o cli-cli-provenance.sigstore.json.sn
sed -E 's/("bundle_url": ?"https:[^"?]*)\?[^"]*"/\1"/' cli-cli-attestations.json > listed && mv listed cli-cli-attestations.json  # drop the signed query
uv run --with cramjam python -c "import cramjam,sys; sys.stdout.buffer.write(bytes(cramjam.snappy.decompress_raw(open('cli-cli-provenance.sigstore.json.sn','rb').read())))" > cli-cli-provenance.sigstore.json

name=vivarium-collective/viva-biogears-compose
token=$(curl -s "https://ghcr.io/token?scope=repository:$name:pull" | jq -r .token)
curl -s -H "Authorization: Bearer $token" -H "Accept: application/vnd.docker.distribution.manifest.v2+json" \
  "https://ghcr.io/v2/$name/manifests/sha256:f40c0b2b9f9ffeca859d70c7221a3c98535d00f7bf133a4d6af7d905c7db813c" \
  -o viva-biogears-manifest-f40c0b2b.json
curl -sL -H "Authorization: Bearer $token" \
  "https://ghcr.io/v2/$name/blobs/$(jq -r .config.digest viva-biogears-manifest-f40c0b2b.json)" \
  -o viva-biogears-config-d93a686d.json
```

uv's are read the same way: its index by digest (`Accept: application/vnd.oci.image.index.v1+json`),
the `linux/amd64` manifest the index lists, that manifest's config blob, and
`gh api "repos/astral-sh/uv/attestations/sha256:<index digest>?predicate_type=provenance"`, its
`bundle_url`'s query dropped the same way.

A refreshed provenance bundle verifies only while sigstore-python's bundled trust root
still covers the certificate that signed it; the tests name the commit, workflow and
digests above, so a refresh updates them too.
