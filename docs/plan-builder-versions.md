# Builder versions: a vetted user's own commit, built on GitHub's runners, run on HPC

**Status (2026-12-07): steps 0 to 2 implemented, in review together in #622** (which includes #611, #612 and this
document's #614); not deployed, and not proven against a real builder repository yet (open question 1). Asked for by
Alex on 2026-12-03 so that vivarium-workbench's "Commit and build" then "Run remotely" works for every workspace this
service lists, not only the ones that ship their own image. It amends [strategy.md](strategy.md) decision 3 and
[goals.md](goals.md) G6. Deploying is a release, as usual. Nothing is on until a deployment names the builder role and
its builder repository: the production config lists the settings a deployment sets, empty, and says how to turn them on
(`kustomize/config/compose-api-rke/api.env`), and the API mounts the builder App's key from an optional `builder-app`
Secret (`kustomize/scripts/sealed_secret_github_app.sh --name builder-app` seals it).

| Step | What | State |
|---|---|---|
| 0 | This document, and the amendments to strategy decision 3 and goals G6 | in review (#622) |
| 1 | The builder role, which also gates draft #611's user versions; a commit checked against a branch of the entry's own repository | in review (#622) |
| 2 | The builder repository and its workflow; dispatch, the run's report, the version recorded and pulled | in review (#622); the workflow is `assets/builder/.github/workflows/build.yml`, for the builder repository |
| 3 | Private entries: built in a sandbox in this cluster, for a builder who also holds the entry's role (`PRIVATE_BUILDER_ROUTE=sandbox`); a private builder repository is the designed fallback | in review (#622); off until a release turns it on, after the cluster checks in [Private entries](#private-entries-step-3) |
| 4 | Listed catalog entries, if admitted (open question 4); caps and clean-up | the per-builder cap only (#622); the rest — |
| 5 | The user's page on the docs site ("Building your own commits"), with the release that turns it on | — |

## Context

- **Coverage today.** The registry lists 56 entries a workspace can be: the 15 `tested` components of
  `registry/manifest.yaml` (which has 25 entries: those, 9 libraries and the core) and the 41 entries of
  `registry/catalog.yaml` that the manifest does not also hold (48 listed). A version at a commit nobody reviewed exists
  only for an administrator (draft #612, built in the privileged pod), or for a prebuilt environment whose own
  repository's CI builds and attests an image (draft #611, "user versions"; viva-biogears declares it). Every other
  workspace has no route.
- **The privileged build cannot take unreviewed code.** A composed build runs `apptainer build` as root in a privileged
  init container, and its read-back runs there too ([plan-environment-versions](plan-environment-versions.md),
  Authorization: "Offering it to users needs an unprivileged builder (rootless Apptainer, or CI)").
- **Locking and reading back run package code too**, unprivileged but in the cluster: locking reads metadata, "which can
  run their build code" (`simulation/build_k8s.py` `lock_script`; [registry-onboarding](registry-onboarding.md),
  "Install-time code"). On 2026-12-03 `pixi lock` in the pinned pixi image ran the `setup.py` of a git source with
  dynamic metadata. `export_uv` locks again (a uv Job), and `contents.inspect_prebuilt_version` imports the image's
  modules.
- **The cluster runs Singularity/Apptainer, not Docker.** Apptainer's supported unprivileged build (`--fakeroot`) needs
  user namespaces, which the cluster is not known to offer (not checked); assembling an image outside Apptainer's build
  would be a workaround.

## Decisions (proposed)

| | Decision | Why |
|---|---|---|
| B1 | **A builder role.** A new setting, `environment_builder_role`, beside `environment_admin_role`, matched against `principal.roles`; the role must exist in the Auth0 tenant (auth0-pulumi). `GET /auth/me` reports `environments:build-own` to its holders and to environment administrators. Empty, the default, turns building off for everyone. It replaces draft #611's "anyone signed in" for user versions too | the boundary stays access control (G6), now over **people** as well as code: an administrator grants the role to people they vouch for |
| B2 | **What a builder may build:** a registry entry (`tested`; `listed` only if step 4 admits it) at a full commit on a branch of **the entry's own repository**, alone or with the entries its composites need. The branch is looked up (`GET /repos/{repo}/branches/{name}`, a name with `:` refused), and the commit must be that branch's head or behind it (`compare/{head}...{commit}`). For a private entry the builder must hold its access role, as its runs must; administrators too (no bypass, [plan-private-repo-usage](plan-private-repo-usage.md) decision 1); while `PRIVATE_BUILDER_ROUTE` is `off` (the default), a builder version with a private entry is refused, before any credential is minted; with `sandbox`, it is built as [Private entries](#private-entries-step-3) says. The `updates` flag draft #612 adds to the manifest is not required | a fork's branch never passes. The flag says which entries may move in versions everyone runs ([plan-entry-updates](plan-entry-updates.md) E2, proposed); a builder version is seen and run by its creator and administrators only (B6) |
| B3 | **Every step that runs the builder's code before a run happens on GitHub-hosted runners, in a builder repository of its own**: never in this service's cluster (but for a private entry's, in its sandbox: step 3), and never in this repository ([Where a builder's code runs](#where-a-builders-code-runs-and-why)) | a runner is a disposable machine outside the cluster's network. A separate repository, because a GitHub App's `actions: write` cannot be limited to one workflow (it also re-runs, cancels and deletes logs), and because in this one a job with `permissions: {}` can still write the Actions cache that the release workflows restore (`.github/actions/setup-python-env`) |
| B4 | **A builder version is recorded by its image's digest**, as a prebuilt one is: definition `Bootstrap: docker` / `From: <image>@sha256:…` (`simulation/prebuilt.py`), pulled by the existing unprivileged pull (`prebuilt_image_of`). **The digest is its identity.** It keeps runtime contract 2 (its image carries this service's runner, as a composed image does), its entries in `spec["entries"]` and the `pixi.toml` this service rendered in `spec["pixi_toml"]`, so access roles and compliance cases apply as for any composed version, and its pixi export serves that toml with the claimed lock. Its workflow run (its id and page, and the recipe and read-back script it was given) goes under `spec["builder"]`, recorded empty when the version is made; the read-back the run reports is stored in the version's own installed, interfaces and findings columns, as an in-cluster read-back is, so the generic checks apply to it, and the `builder` record marks all of it as the run's claim. Its lock goes in the lock columns, marked so, and is never matched by `find_by_lock`. **A version whose reported image is already a version of the environment fails**, with a reason that names no other version (one environment holds an image once, `environment_tables.py`) | the run's report binds the digest and nothing else: the lock comes from the same untrusted job as the image. So a builder cannot claim an administrator's lock, a second registrant is not handed the first one's version, and a hidden version stays hidden |
| B4a | **A builder version is never built by the cluster's builder** (a private entry's is built in its sandbox, unprivileged: step 3). If its pull fails, it fails, with the reason. Today any pull failure falls back to a build (`simulation/handlers.py` `_download_or_build_container`: the Kubernetes build, the SLURM build, or joining one under way); the refusal comes before all three. Its read-back is the workflow's (B3), not the cluster's Jobs; the run reports no uv export yet, so a builder version has none | the privileged builder, and the cluster, must never run a builder's code before a run |
| B5 | **The proof is the run's own report.** Only the workflow's three trusted jobs, fetch, publish and failure (which runs when publish did not succeed), may request a GitHub OIDC token (`id-token: write`); the build job cannot. Publish sends the digest with its token, and the service checks the token's issuer, audience (one per endpoint), `repository_id` and `repository_owner_id`, workflow file at `refs/heads/main`, `event_name` (`workflow_dispatch`), the workflow's commit (`workflow_sha`) against the one an administrator approved, and `run_id` and `run_attempt` against the run it dispatched. The dispatch pins `X-GitHub-Api-Version` (2026-03-10) and believes only a 200 that names the run (`workflow_run_id`, `html_url`, as GitHub documents it); a bare 204 is a failure. One report per run is taken, and fetch is checked the same way before it is given anything. PyPI's trusted publishing checks the owner, repository, workflow and environment; this also binds the commit and the run. `job_workflow_ref` (reusable workflows only), when present, must equal `workflow_ref`; `sha` is not relied on. The report is `{digest, lock, read_back}`, its read-back only the files the cluster's own read-back writes, at most 4 MiB (read no further: 413); a malformed one is 422, an image the environment holds 409, and a refusal repeats nothing the run sent. The service names the image itself, `ghcr.io/<builder repository, lower-case>@<digest>`, and judges the read-back's port types within a budget (1,000,000 steps, 64 levels), as for any read-back. Nothing secret is a dispatch input: every job of a run can read its inputs | it works for private repositories, where GitHub's artifact attestations need GitHub Enterprise Cloud (draft #611, "Limits"); a workflow edited on another branch, a re-run, or a run nobody asked for does not pass |
| B6 | **Restricted to its creator** (draft #611's `restricted_to` column, which main does not have yet): only its creator and environment administrators see and run it (`environments/versions.py` `may_see` in draft #611), and for a private entry only those of them who hold its access roles. **It is never made a default:** `PUT …/default` refuses it with a 409, and any version whose image a builder version holds. To make a change everyone's, an administrator reviews the commit, then makes a version at it through the reviewed route (a manifest PR, or [plan-entry-updates](plan-entry-updates.md)), which builds and checks it anew, in the privileged pod | its compliance verdicts are read from results its own image writes (`compliance_runs.py`), and its read-back is the builder's claim, so neither can vouch for it to anyone else. The same holds for draft #611's user versions, which that draft lets an administrator promote (open question 8) |
| B7 | **Its compliance cases run and are shown, read as the version is seen; they do not refuse the creator's runs.** The service starts them with no owner; while the version is restricted, such a run is read only by those who may see the version, its creator and environment administrators (`authorization.can_read` and `readable_clause`, from the version's `restricted_to` as it stands when the run is read): an `admin_role` holder who is not an environment administrator does not read them, the creator cannot change their visibility, they are not in the creator's `mine=true` listing, and those who may read them may cancel them. Not built yet: today a version whose cases failed refuses its entry, and one whose cases are still running keeps the manifest's level (`registry/validation.py` `_registry_reason`, from `environments/admission.py`'s standing); for a builder version the creator's runs are to be admitted, a change to that check, whose standing today knows nothing of who runs | the creator is testing their own change, and the verdicts are theirs to read, not a gate (B6) |
| B8 | **Caps:** a per-builder cap on versions building at once (draft #611's `user_versions_building_max`, counted while a version is `resolving`, its run on GitHub, and `building`, its pull; its creator retires it only once it is ready or failed), a global cap on dispatched builds, and retirement of a builder's unused versions and their images after a period an administrator sets (the last two not built yet) | GitHub minutes, package storage and HPC scratch are shared |

**Asking first.** `POST /registry/mash-ups/versions/check` takes the same request and answers as
`POST /registry/mash-ups/versions` would (401, 403, 422, 429, in the same words; 200 with where it would be built),
making nothing and asking GitHub nothing. A client asks it before it commits or pushes, so a person learns first whether
this service will build their commit, and why not. Only GitHub's answer, that each commit is on its branch of the
entry's own repository, waits for the request itself.

## Where a builder's code runs, and why

This table answers the question a reviewer asks first, and step 5's user page repeats it.

| Step | Runs the builder's code? | Where | Why there |
|---|---|---|---|
| Lock (`pixi lock`), install, build the image | yes: locking runs a git source's build backend; installing runs it again | GitHub runner, the builder repository's untrusted job: `permissions: {}`, no secrets, no OIDC token | a disposable machine with nothing to steal or reach |
| Read-back (installed packages, interfaces, type tables; a uv export later) | yes: it imports the code | the same job; reported and recorded as the builder's claims (open question 6) | the same. A false claim misleads only the creator's own version (B6) |
| Push the image and report it | no | GitHub runner, the trusted publish job: the package and OIDC permissions, no user code | the job with permissions never runs the builder's code |
| Verify and record | no | this service | checks the report (B5) |
| Pull the image | no | HPC, the existing unprivileged `singularity pull docker://…@sha256:…` | the same pull prebuilt versions use |
| *Private entry (step 3):* clone its sources | no | the sandbox Job's `clone` container: git alone, the only one given the token, a token of its own revoked once cloned | the token never meets the builder's code |
| *Private entry:* lock, install, read back, pack the workspace | yes | the sandbox Job's `install` container: unprivileged, no credential, no shared files, the public internet only ([Containment](#containment)) | nothing in it to steal, and nothing reachable from it |
| *Private entry:* make the image | no | the sandbox Job's `assemble` container: takes what `install` left as data, converts it as a pulled image is converted | its code runs nowhere until a run |
| *Private entry:* place the image | no | the sandbox Job's `copy` container: the images folder alone | the version's own path, chosen by this service |
| Compliance cases | yes | HPC, the service's runs, read as the version is seen (B7) | a run is what the version is for |
| The builder's runs | yes | HPC, as the service user, `singularity run --compat`, seeing only the run's own directory | the purpose. Not an isolation boundary: it is covered by vetting people (B1), as decision 3 now says |

## The builder repository and its workflow (step 2)

A repository holding only the workflow, under the same organization; its `main` is protected (open question 1).
`workflow_dispatch` takes one input, the version's id, which is not a secret; fetch gets everything else (B5).

1. **fetch** (trusted, `id-token: write`): gets the version's build files from this service (`pixi.toml`, the runner,
   the OCI recipe and the read-back script, as recorded at dispatch), authenticated by its OIDC token; for a private entry (step 3), the source with a read-only GitHub App token,
   Git LFS objects included. Uploads them as an artifact.
2. **build** (untrusted, `permissions: {}`): `pixi lock`, the direct-URL wheel checks the in-cluster build makes
   (`environments/pixi.py`), an OCI image equivalent to `pixi.py`'s Apptainer template (keeping its `%environment` and
   `%runscript`), and the read-back. Uploads the image and the files.
3. **publish** (trusted, runs no user code, in a GitHub Environment restricted to `main`): pushes the build's image
   archive to the builder repository's package with `skopeo copy` from `docker-archive:` (nothing is unpacked in the
   trusted job), takes the digest skopeo reports for what it pushed, then reports it, the lock and the read-back to this
   service with its OIDC token. It needs nothing from fetch.
4. **failure** (trusted, runs no user code): when publish did not succeed (a job failed, timed out or was cancelled),
   tells this service with its OIDC token, so the version fails now rather than at its deadline.

The package is made public once, after the first run pushes to it (GitHub makes a new package private, and the
organization must allow public packages): the cluster pulls a builder version's image anonymously.

No job uses the Actions cache (the workflow sets `cache-mode: none`, which no job overrides): one builder's build could
otherwise poison the next one's, or a trusted job's. Every
action is pinned by commit SHA, and anything the build job produced reaches a trusted job's script only through `env`,
never through `${{ }}` in a `run:` step.

This service dispatches through a GitHub App installed on the builder repository alone, records the run's id on the
version, which stays `resolving` until the run's verified report and is then `building` while its image is pulled
(kept across restarts), and finishes the version when the run reports. It fails the version
when a trusted `if: failure()` job reports the failure (with the same OIDC checks), when GitHub says the run ended
without a report, or at a deadline, so a version is never left `resolving` and holding B8's cap; a version a restart left `building` is pulled again. A report is untrusted
input: its size is capped and its files checked against their schemas before they are stored, and the web app shows a
builder's claims as text. `simulation/prebuilt.py`'s rule "Only images an administrator registered run" becomes "only images an
administrator registered, or a builder version's verified report named".

## Private entries (step 3)

A public repository's Actions logs and artifacts are public, so a private entry's build cannot run in the builder
repository. The route is a setting, `PRIVATE_BUILDER_ROUTE`:

| Value | A builder version with a private entry |
|---|---|
| `off` (the default) | refused, before any credential is minted |
| `sandbox` | built in this cluster, in a sandbox namespace, for a builder who holds the builder role **and** every requested entry's access role (B1, B2: vetted twice; administrators get no bypass) |
| `github` | the fallback, designed below and not built: the service refuses to start with it |

`/check` answers `built_on: "sandbox"` exactly when create would build there. The version records `spec["builder"] =
{"place": "sandbox"}` when made, and its Job and simulator once started, so every guard keyed on a builder version
holds unchanged: its read-back and lock are its claims (B4), it is never built by the cluster's builder, made a
default, or seen by others (B4a, B6). Administrators' builds of private entries do not change.

**Why not a private builder repository (the decision this replaces).** It needed a credential the HPC pull could use
for a private package, and the container registry (ghcr.io) refuses GitHub App installation tokens for private
packages: only a person's classic token or a workflow's own `GITHUB_TOKEN` reads them. It would also spend private
repositories' Actions minutes. Both are why it is now the fallback.

### The sandbox Job

One Job per version (`compose_api/simulation/build_sandbox.py`, followed by `compose_api/environments/sandbox.py`), in
a namespace of its own (`kustomize/overlays/compose-api-rke-sandbox`). Its containers run in order:

| Container | Runs the builder's code | Given |
|---|---|---|
| `fence` | no | nothing: it checks the network (below) and fails the Job if the cluster is reachable |
| `clone` | no (git alone) | the private sources' token, the only container that mounts it |
| `install` | **yes**: `pixi lock`, `pixi install --frozen`, the read-back, `tar` of the workspace | an empty work directory; the public internet |
| `assemble` | no | `install`'s files, read-only; the pinned pixi image by digest |
| `copy` | no | `assemble`'s output, read-only; the images folder, as the service user (its owner) |

`install` writes only data: the lock, the read-back files and the workspace as a layer. `assemble` takes a file only if
it is a regular file (never a link) under 4 MiB, the report's limit (B5), and makes the image the way a pulled image is
made: the layer appended to the pinned pixi image (`skopeo`, `umoci`), with the same environment and entrypoint the
GitHub route's recipe sets (`pixi.image_config`), then converted to SIF by an unprivileged `apptainer build` from an
OCI archive, which unpacks layers as it unpacks any registry image's. `copy` places the image and the read-back at the
path the version's simulator names: its simulator is made before the Job, so the path is this service's choice, never
the build's. The version then takes them as a workflow run's report is taken (`builder.judged`, the same schemas,
budget and lock rules) and finds its image as any version does, never building it (B4a).

### Containment

1. **People:** the builder role and the entry's access role (B1, B2).
2. **No privilege:** every container runs as the sandbox's own user (`SANDBOX_RUN_AS_UID`, never root and never the
   service user, with none of its groups), but `copy`, which runs none of the build and writes the images folder as
   its owner; each with no capability, no privilege escalation, the runtime's default seccomp profile and a read-only
   root filesystem. The namespace enforces PodSecurity
   `restricted`, so the API server refuses a pod that asks for more, whatever the service renders.
3. **No credential:** no service account token is mounted, and none can be (the namespace's default account mounts
   none). The token is minted for this Job alone (`source_credentials.fresh_token_for`, never the shared cache),
   mounted only in `clone`, and revoked (`DELETE /installation/token`) as soon as `clone` has ended, or when the
   Job cannot be made. The clones are in a volume only `clone` writes; `install` reads them.
4. **No cluster or campus network:** the namespace's NetworkPolicy denies all ingress and allows egress only to the
   cluster's DNS and to the internet outside 10/8, 172.16/12, 192.168/16, 169.254/16, 100.64/10, 127/8 and the
   campus's own block, 155.37.0.0/16 (its HPC submit nodes are on public addresses). The `fence` container makes this
   fail closed: before anything else runs it tries the cluster's API, the kubelet on its own node, the metadata address
   and every `SANDBOX_FENCE_TARGETS` host (this service, Postgres, the SSH gateway, an HPC submit node, the shared
   filesystem's server), at every address its name resolves to, and passes only if every try timed out, as a dropped
   connection does: a target that answers or refuses, a name that does not resolve, or a fence that cannot probe (no
   `timeout`, or the cluster's DNS server, its one allowed address, not answering) fails the Job. A cluster that does
   not enforce the policy never runs a builder's code. (A cluster whose pods use a node-local DNS cache, on a
   link-local address, fails every build here until the policy allows that address.)
5. **No shared files:** `install` mounts nothing of the shared filesystem. The sandbox's only claim is a volume of the
   images folder alone, mounted only in `copy`, which places only regular files (never a link) and an image of at
   most 20 GiB. What a build placed is removed when its version fails.
6. **Bounded:** every container has CPU, memory and scratch limits (`SANDBOX_CPU`, `_MEMORY`, `_EPHEMERAL_STORAGE` for
   `install` and `assemble`), the namespace's quota holds four builds at once whoever started them (a fifth waits),
   and the build deadline and the per-builder cap (B8) apply as on the GitHub route.

Where it still runs: lock, install and read-back, only in `install`; runs and compliance cases on HPC, as for every
builder version (B7).

**What this does not yet cover:** `assemble` fetches its tools (skopeo, umoci, Apptainer) from conda-forge pinned by
version, not by hash; and a wheel the toml names by URL is checked against its hash in one download and installed from
another. Pinning both by hash is a follow-up.

### Sandbox: what was proven

Before the code, in Docker and in a local Kubernetes cluster (kind, Calico):
- **Unprivileged image making:** as uid 16997, read-only root, all capabilities dropped, default seccomp, no user
  namespace, `skopeo` + `umoci` + `apptainer build` (conda-forge 1.6.0) made a SIF from the pinned pixi image and a
  workspace layer; the cluster's Apptainer 1.3.6 runs it (`apptainer run --compat`), with the runner as entrypoint.
  Apptainer needs a passwd entry for the uid (a ConfigMap) and its temporary and cache directories on scratch; skopeo
  needs a registries file and policy of its own; `oci-archive:` is used because Apptainer misreads `oci:path:tag`.
- **Unprivileged install:** `pixi lock` and `pixi install --frozen` of a git source, as the service user, at the final
  image's workspace path.
- **A hostile install:** links to `/etc/passwd` and to the output, an oversized file, and a layer with `../`, absolute,
  symlinked-directory and hard-link entries aimed at the output: `assemble` refused the links and the oversized file,
  and the output held only the lock and the image.
- **The fence:** without the policy the Job failed, naming the Service, the kubelet and the API it reached; with it,
  it passed and reached pypi.org. A privileged pod in the namespace was refused at admission.

**Before turning it on (the cluster):** confirm that the cluster's network plugin enforces NetworkPolicy, the
cluster's pod and Service ranges, and how its pods reach DNS; size the quota to its nodes; apply
`overlays/compose-api-rke-sandbox`, set `SANDBOX_FENCE_TARGETS`, then set `PRIVATE_BUILDER_ROUTE=sandbox` in a
release. The fence fails closed if any of it is wrong.

### The fallback: a private builder repository (`github`, designed, not built)

If in-cluster builds are given up, private entries build in a private builder repository per access role (decision 7),
running the same workflow. The image does not come back through the container registry (above): the publish job
uploads it as an Actions artifact kept for a day, the service downloads it with the App's installation token, which
the artifacts API accepts (`actions: read` on that repository), and the same unprivileged `assemble` conversion makes
the SIF, so no registry credential reaches HPC. **Cost:** private repositories' minutes come from the organization's
monthly allowance, then are billed; artifacts count against its storage until they expire. It is built only when
chosen; until then the setting refuses it.

**Until a route is turned on, the stopgap:** an administrator makes a version of a private entry at a commit on a branch of the
entry's own repository, built in-cluster as any administrator's version is, for an entry the manifest flags `updates:
branches`.

## Relation to other plans

- **Draft #611 (user versions)** supplies `restricted_to` and the per-user cap. Step 1 replaces its "anyone signed in"
  with the builder role. Its route (a workspace's own CI builds the image, checked against Sigstore) stays for the
  environments that declare `user_builds`; builder versions use B5 instead.
- **Draft #612 and [plan-entry-updates](plan-entry-updates.md)** stay as they are for administrators: the `updates` flag (draft #612),
  and E5's refusal of a moved commit until its cases pass, apply to versions everyone may run. Builder versions are
  seen and run by their creator and administrators only (B2, B6, B7).
- **[strategy.md](strategy.md) decision 3**: its trigger, "a process a collaborator wrote", is met for people who hold
  the builder role. The untrusted runtime stays parked, and the amendment gives the reason.

## Open questions (for review)

1. **The builder repository's `main`.** B5 trusts what runs from it, so who may push there, and its ruleset, decide
   what the proof is worth; B5's `workflow_sha` pin and the publish job's Environment narrow it to an approved commit.
2. The role's name, and who grants it.
3. The numbers in B8: caps, and how long an unused builder version is kept.
4. Whether `listed` catalog entries may be built and run as builder versions. The service runs `tested` or higher
   (`registry/validation.py` `_level_reason`, `environments/lifecycle.py` `composable`); admitting them is step 4.
5. Whether B7 is right, or compliance should refuse a builder's runs as it refuses others.
6. The read-back: the workflow's claim (as above), or a first-hand one in the cluster, which runs the builder's code
   there.
7. ~~One private builder repository for every private entry, or one per access role.~~ Decided: one per access role;
   now the fallback's, not step 3's route ([Private entries](#private-entries-step-3)).
8. Whether draft #611's user versions should stop being promotable too, for B6's reason.
9. ~~How step 3 hands the private package's pull credential to the HPC pull over SSH without it showing in a process
   list or a log.~~ Superseded: the container registry refuses GitHub App tokens for private packages, so there is no
   such token to hand over; the sandbox places its image on the shared filesystem, and the fallback downloads an
   artifact ([Private entries](#private-entries-step-3)).

## Verification

- Each step's PR: its tests, including one that would have caught the problem it fixes.
- Coverage: build every entry the route admits at its default branch's head, read its classes back, run one composite;
  report it as "N of 56", each failure named.
- Live, after the release: an administrator and a builder each build and run a commit of a tested entry and of a
  conda-engine one (and of a listed one, if admitted); a signed-in user without the role is told to ask for it.
