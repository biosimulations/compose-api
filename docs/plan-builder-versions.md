# Builder versions: a vetted user's own commit, built on GitHub's runners, run on HPC

**Status (2026-12-10): steps 0 to 4 implemented in #622** (which includes #611, #612 and this document's #614; step 3
without the private image's return); the production config names the builder repository for public entries, deployed
with the release that ships #622; not yet proven by a real builder run (open question 1). Asked for by
Alex on 2026-12-03 so that vivarium-workbench's "Commit and build" then "Run remotely" works for every workspace this
service lists, not only the ones that ship their own image. It amends [strategy.md](strategy.md) decision 3 and
[goals.md](goals.md) G6. Deploying is a release, as usual. Nothing is on until a deployment names the builder role and
its builder repository. The production config (`kustomize/config/compose-api-rke/api.env`) names them for public
entries: the role `builder`, vivarium-collective/compose-builder and the builder App compose-api-builder, whose key the
API mounts from the `builder-app` Secret (`kustomize/scripts/sealed_secret_github_app.sh --name builder-app` seals it,
into the overlay). It names no access role's repository yet (`BUILDER_ROLE_REPOSITORIES`), so private entries are
refused until their image can come back to the cluster. The local overlay turns builder versions off.

| Step | What | State |
|---|---|---|
| 0 | This document, and the amendments to strategy decision 3 and goals G6 | in review (#622) |
| 1 | The builder role, which also gates draft #611's user versions; a commit checked against a branch of the entry's own repository | in review (#622) |
| 2 | The builder repository and its workflow; dispatch, the run's report, the version recorded and pulled | in review (#622); the workflow is `assets/builder/.github/workflows/build.yml`, for the builder repository |
| 3 | Private entries: a private builder repository | in review (#622): the settings, the trust, the dispatch and the private sources' fetch; the image's return is not built yet |
| 4 | Listed catalog entries, if admitted (open question 4); caps and clean-up | in review (#622): the per-builder cap, the check of the repository before a dispatch, the month's private minutes, the cancelling of a failed version's run, the finding of a run whose dispatch answer was lost; the rest — |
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
| B2 | **What a builder may build:** a registry entry (`tested`; `listed` only if step 4 admits it) at a full commit on a branch of **the entry's own repository**, alone or with the entries its composites need. The branch is looked up (`GET /repos/{repo}/branches/{name}`, a name with `:` refused), and the commit must be that branch's head or behind it (`compare/{head}...{commit}`). For a private entry the builder must hold its access role, as its runs must; administrators too (no bypass, [plan-private-repo-usage](plan-private-repo-usage.md) decision 1); a builder version's private entries are built in their access role's private builder repository, one role per version, and refused, before any credential is minted, when they need two roles or a role this service has no such repository for. The `updates` flag draft #612 adds to the manifest is not required | a fork's branch never passes. The flag says which entries may move in versions everyone runs ([plan-entry-updates](plan-entry-updates.md) E2, proposed); a builder version is seen and run by its creator and administrators only (B6) |
| B3 | **Every step that runs the builder's code before a run happens on GitHub-hosted runners, in a builder repository of its own**: never in this service's cluster, and never in this repository ([Where a builder's code runs](#where-a-builders-code-runs-and-why)) | a runner is a disposable machine outside the cluster's network. A separate repository, because a GitHub App's `actions: write` cannot be limited to one workflow (it also re-runs, cancels and deletes logs), and because in this one a job with `permissions: {}` can still write the Actions cache that the release workflows restore (`.github/actions/setup-python-env`) |
| B4 | **A builder version is recorded by its image's digest**, as a prebuilt one is: definition `Bootstrap: docker` / `From: <image>@sha256:…` (`simulation/prebuilt.py`), pulled by the existing unprivileged pull (`prebuilt_image_of`). **The digest is its identity.** It keeps runtime contract 2 (its image carries this service's runner, as a composed image does), its entries in `spec["entries"]` and the `pixi.toml` this service rendered in `spec["pixi_toml"]`, so access roles and compliance cases apply as for any composed version, and its pixi export serves that toml with the claimed lock. Its workflow run (its id and page, and the recipe and read-back script it was given) goes under `spec["builder"]`, recorded empty when the version is made; the read-back the run reports is stored in the version's own installed, interfaces and findings columns, as an in-cluster read-back is, so the generic checks apply to it, and the `builder` record marks all of it as the run's claim. Its lock goes in the lock columns, marked so, and is never matched by `find_by_lock`. **A version whose reported image is already a version of the environment fails**, with a reason that names no other version (one environment holds an image once, `environment_tables.py`) | the run's report binds the digest and nothing else: the lock comes from the same untrusted job as the image. So a builder cannot claim an administrator's lock, a second registrant is not handed the first one's version, and a hidden version stays hidden |
| B4a | **A builder version is never built in the cluster.** If its pull fails, it fails, with the reason. Today any pull failure falls back to a build (`simulation/handlers.py` `_download_or_build_container`: the Kubernetes build, the SLURM build, or joining one under way); the refusal comes before all three. Its read-back is the workflow's (B3), not the cluster's Jobs; the run reports no uv export yet, so a builder version has none | the privileged builder, and the cluster, must never run a builder's code before a run |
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
| Compliance cases | yes | HPC, the service's runs, read as the version is seen (B7) | a run is what the version is for |
| The builder's runs | yes | HPC, as the service user, `singularity run --compat`, seeing only the run's own directory | the purpose. Not an isolation boundary: it is covered by vetting people (B1), as decision 3 now says |

## The builder repository and its workflow (step 2)

A repository holding only the workflow, in any organization the builder App is installed on (the first ones are in
vivarium-collective: `compose-builder`, public, and `repo-v2ecoli-builder`, private); its `main` is protected (open
question 1).
`scripts/create_builder_repository.sh` makes one, the public one or an access role's private one, from one
deterministic commit of `assets/builder`, so a single approved `BUILDER_WORKFLOW_SHAS` commit covers every builder
repository; `--sha` prints that commit, and `--dry-run` the GitHub calls it would make. On GitHub Free a private
repository has no environments or rulesets, so an access role's repository there is made without the `publish`
environment and the ruleset on `main`, which compose-api does not rely on (B5); `main` is then kept by who may write
to the repository.
`workflow_dispatch` takes one input, the version's id, which is not a secret; fetch gets everything else (B5).

1. **fetch** (trusted, `id-token: write`): gets the version's build files from this service (`pixi.toml`, the runner,
   the OCI recipe and the read-back script, as recorded at dispatch), authenticated by its OIDC token; for a private entry (step 3), the source with a read-only GitHub App token,
   Git LFS objects included. Uploads them as an artifact.
2. **build** (untrusted, `permissions: {}`): `pixi lock`, the direct-URL wheel checks the in-cluster build makes
   (`environments/pixi.py`), an OCI image equivalent to `pixi.py`'s Apptainer template (keeping its `%environment` and
   `%runscript`), and the read-back. Uploads the image and the files.
3. **publish** (trusted, runs no user code, in a GitHub Environment restricted to `main`): pushes the build's image
   archive to the builder repository's package with `skopeo copy` from `docker-archive:` (the trusted job unzips only
   the artifact upload-artifact zipped; nothing in the image is unpacked), takes the digest skopeo reports for what it
   pushed, then reports it, the lock and the read-back to this service with its OIDC token. It needs nothing from fetch.
   A private repository's publish pushes nothing: it finds the run's artifact `image` (the build's image.tar, zipped)
   through the API and reports its id with the size and sha256 it measured of the image.tar it downloaded,
   `{image_artifact_id, image_sha256, image_bytes, lock, read_back}`. The service takes such a report by making the
   image in the cluster from that artifact ("How a private build's image comes back", below), which checks it against
   them; a public repository's report must name a digest. A report over `BUILDER_ARTIFACT_MAX_BYTES` fails the version
   before anything starts.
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

**Turning it on, and back off.**
- The first run: a builder who is not an environment administrator makes the first builder version once the release
  is deployed (an administrator's mash-up version is always built in this cluster, never on GitHub:
  `_builds_on_github_within_cap`). GitHub makes the run's new package private, so its pull fails, saying so. An
  organization owner then makes the package (`ghcr.io/<builder repository>`) public in its settings, and the builder
  asks for the version again.
- The role: give it to a few people until the caps of B8 exist. Each builder version's image is pulled onto HPC
  storage and its compliance cases run there.
- `BUILDER_ROLE_REPOSITORIES` names a role's private repository, and the service starts with it only together with
  the artifact settings (the Kubernetes backend, `BUILD_K8S_ARTIFACT_IMAGE`, `BUILD_K8S_ACCOUNTS_CONFIGMAP`; the
  production overlay brings both): a role's run reports an artifact, which only that conversion can turn into an image,
  so each run would otherwise spend its private minutes and then fail. A repository is made by
  `create_builder_repository.sh --role` and moved to the new builder commit with `--replace` whenever `assets/builder`
  changes; the old commit stays approved until no run of it is awaited.
- Off again: blank `ENVIRONMENT_BUILDER_ROLE` and the `BUILDER_*` settings and deploy, keeping the release. New
  requests are refused and runs' reports are not taken; builds already started fail at their deadline; an environment
  administrator retires the builder versions that are ready. Do not put the image back to the release before: its
  startup migration does not know this one's (`1b7e4c9a2d58`), so it stops. An older image needs
  `alembic downgrade 83ef5772d093` first, and only while no version is restricted or a builder's
  (`restricted_to IS NULL AND NOT spec ? 'builder'` for every row): an older release shows a restricted version to
  everyone and may take a builder's claimed lock as a build's.

**Moving the builder repositories to another organization** (for example from vivarium-collective to biosimulations).
compose-api knows each builder repository only by its settings (name, repository id, owner id), and ties none to an
organization, so a move is a change of settings, with no code change:
1. Install the builder App (created for "Any account") on the new organization, for the new repositories alone.
2. Make each repository there with `scripts/create_builder_repository.sh` at the same builder commit: the public one,
   then one per access role (`--role`). It prints each one's settings.
3. Wait until no builder version awaits a run of the old repositories: a run of a repository no longer configured is
   given nothing, and its version fails at its deadline.
4. Set `BUILDER_REPOSITORY`, `BUILDER_REPOSITORY_ID`, `BUILDER_REPOSITORY_OWNER_ID` and `BUILDER_ROLE_REPOSITORIES` to
   the new ones (`BUILDER_WORKFLOW_SHAS` and `BUILDER_AUDIENCE` do not change), and deploy. The private repositories'
   minutes are then spent from the new organization's allowance, under the same ceiling.
5. Archive the old repositories. Keep the old public repository's package public while versions built there are in
   use: the cluster pulls their images from it again when an image must be pulled anew.

## Private entries (step 3)

A public repository's Actions logs and artifacts are public, so a private entry is built in a private builder repository
running the same workflow. Its package is private, and this service pulls with a read-only registry credential. Nobody is
given read access to it; GitHub's organization owners can read it anyway, as they can the entry's own repository. The
service serves each build's log only to holders of the entry's access role, administrators included only if they hold
it ([plan-private-repo-usage](plan-private-repo-usage.md) decision 1, and its Design B). Administrators' in-cluster builds of
private entries (the clone Secret) do not change.

**Decided (open questions 7 and 9):**
- **One private builder repository per access role** (v2ecoli's `repo-v2ecoli` first). What one holds (its packages,
  Actions logs and artifacts) is then only that role's code, so access to one repository, granted or leaked, reaches no
  other role's entries: the same boundary the access roles already draw. Each new private role adds a repository and
  its App installation.
- **Superseded: the pull credential.** GitHub's container registry refuses GitHub App tokens, so a private build's image
  comes back as the run's Actions artifact `image` instead (below), and no registry credential is used. As first
  decided: **the pull credential is short-lived and travels on standard input.** For each pull the service mints a token that can
  only read packages, valid for about an hour, and sends it over the SSH connection's standard input into the pull
  command's environment, never in its arguments or a file, so it shows in no process list or log, and a leaked one
  expires. Before it is built: check that the container registry accepts such a token for a private package, and a
  test shows the token in neither the command line nor any log.

**Minutes (step 4).** A private repository's runs spend its organization's plan's Actions allowance (GitHub Free for
organizations: $12 of compute a month, about 2,000 minutes of the Linux runners the workflow uses, shared with every
other private repository there), so the private builds of a calendar month (UTC) may spend `builder_private_minutes_max`
together (default 1,000), all roles counted as one.
- Each run counts at its longest (`RUN_MINUTES`: the sum of the workflow's jobs' `timeout-minutes` and two minutes a
  job, for the rounding up and a job's end after its limit; held to the file by a test) from the moment its version is
  made until its jobs' minutes are measured once the run ended: every attempt's jobs, each rounded up to the minute, as
  GitHub bills them. A recorded run not yet measured counts however long ago its version was made (a run may wait in
  GitHub's queue past any bound), and a run at a commit not approved is never measured, so counts at its longest.
- A version that failed before its run was asked for counts none, nor does one GitHub refused outright (a client error
  other than a time-out or a request to slow down); one whose dispatch may have got through counts, even if GitHub's
  answer was lost.
- A run made before the month began counts in it too, while it may still be spending (up to its version's deadline to
  start, then its longest): too much, never too little.
- A private run still queued or running once its version failed (its deadline passed, it was re-run, or it failed
  after its report) is cancelled, with a token that may write Actions in its repository alone; it then spends no more
  than its failure job (which a cancel runs: it is `always()`), and is measured once it ended. A run whose version is
  building or ready is left. The public repository's runs, which spend nothing, are not cancelled.
- A run whose dispatch answer was lost (asked, no run recorded) is looked for by the name it was dispatched under (the
  workflow's `run-name`, `build <version>`) among the role repository's dispatched runs made from its dispatch to its
  version's deadline (ten minutes either side, for the clocks): one so named, no other version's, is recorded as its
  (then cancelled and measured as any). Once that time has passed, none so named means none started, and it no longer
  counts; of two so named, neither is taken, and it stays counted at its longest, looked for no more.
- Every job runs in a run's first attempt alone, so a re-run spends no minute; that holds for runs at an approved
  commit, so a builder repository's main moves to a new builder commit (`create_builder_repository.sh --replace`) and
  the commits before the guard are taken out of `BUILDER_WORKFLOW_SHAS`.
- A request whose run could take the month past the ceiling is refused (429), counted under one lock, so two at once
  cannot both pass. That also bounds how many private runs build at once (two, at the default), so there is no separate
  cap on them; the public repository's runs spend no paid minutes and are not counted. `POST …/check` does not count
  minutes: like GitHub's answer, they are the request's.

The ceiling counts this service's runs alone, and leaves the rest of the allowance to the organization's other private
repositories; whether use past the allowance is billed or stopped is the organization's own budget setting.
Storage is not counted here: artifacts and packages share 500 MB on GitHub Free, billed by the hour past it, so a
private build's image, which comes back as the run's artifact, is compressed and deleted once converted.

**Private sources.** The run's trusted fetch job clones the version's private sources, and its untrusted build job,
which runs their code, is given the clones and never a credential.
- `/builder/fetch` gives a role's run, beside its build files, a token minted for this fetch alone by the App that
  reads private sources (`GITHUB_APP_ID`): read-only (`contents: read`), for exactly the version's private
  repositories, valid an hour at most, never cached, given to the run's first fetch alone (409 after), and only when
  every private source is of the role whose repository runs it (never to the public repository's runs); with each
  source's commit and the gitconfig that fetches each from its clone (`build_k8s.gitconfig_for`, as the cluster's
  private builds do). No token to be had answers 503, and the run fails.
- The fetch job fetches each source at its commit into a bare clone (`git/<i>`: a `.git` folder would be left out of
  the artifact), sending the token in a header git keeps in no file, masked in the log; checks the commit it got, and
  gives it a ref (the artifact drops empty folders, and git takes a folder without `refs/` for no repository); then
  revokes the token, whether or not the clones were made.
- The build job's lock is given the clones and the gitconfig read-only, and the recipe binds them into its install
  alone, read-only, so no layer of the image keeps them; git reads that gitconfig there (`GIT_CONFIG_GLOBAL`). The
  lock keeps each source's own URL. Both were proven with pixi's image before this was built: the lock recorded the
  URL of a repository that does not exist, fetched from its clone, and the installed image held no clone and no
  gitconfig.
- The clones are in the run's `bundle` artifact (a day), in the role's own repository, as its image is.
- A source's Git LFS files (v2ecoli's ParCa state is one) come with it: the fetch job runs `git lfs fetch` for each
  source's commit with the same token, into the one store beside the clones (`git/lfs`, the `lfs.storage` the served
  gitconfig names, as the cluster's own clone step keeps them), leaving no second copy in a clone. A refused LFS fetch
  fails the job (its token is still revoked) rather than hand the build the few bytes of a pointer file.
- Known limit: the gitconfig is made before the lock, from the entries' own URLs, so a dependency's git URL that a
  private source's URL is a prefix of (`…/v2ecoli-utils` beside `…/v2ecoli`) is sent to a clone that is not there:
  the lock fails, and nothing is fetched from elsewhere.

**How a private build's image comes back (step 6).** The run's artifact `image` is a zip of the build's image.tar
(`docker save`), which is the untrusted build's own output. This service takes it, and the cluster makes the image from
it, in this order:
1. The API process mints a read token (`actions: read`, for the role's repository alone, from the builder App), checks
   the artifact against its listing (named `image`, that run's, not expired, within `BUILDER_ARTIFACT_MAX_BYTES` and a
   zip's overhead), streams the zip to a staging folder on the shared store (`<store>/<namespace>/builder-artifacts/<Job>`,
   owner-only) no further than the size GitHub listed, and revokes the token. The zip is written there, never opened.
2. The conversion Job (`build_k8s.artifact_job`) holds no token, and its pod has no network: the production overlay's
   NetworkPolicy selects its pods by a label and allows nothing, in or out. Its steps run in order. `fence` tries a TCP
   connection to the cluster's API server and to a public address and fails the Job if either is accepted, so a cluster
   that does not enforce the policy never reaches the archive. `stage` mounts the shared store read-only and copies the
   zip, a regular file, to scratch without opening it. `extract` (compose-api's own image, the standard library alone;
   it mounts scratch alone) writes the zip's one member, `image.tar`, to scratch only if it is exactly the size and
   sha256 the run's trusted publish job measured of it, and never more bytes than that. `convert` (apptainer,
   unprivileged, as the service user) removes the zip and runs `apptainer build image.sif docker-archive:image.tar` in
   scratch. `copy`, the only step that writes the shared store, copies the SIF through a partial file and a rename.
   The zip is copied rather than its folder mounted by `subPath`: the kubelet resolves a `subPath` as root, which the
   shared filesystem squashes, so it would need every folder above the zip to be open to others. Every step is the service user with every capability dropped, the runtime's
   default seccomp profile and a read-only root filesystem; scratch is an emptyDir of four times the size cap.
3. The staging folder is removed when the conversion ends or fails. A cancelled conversion (a restart is one) leaves
   it, since its Job may still be reading it, and the service sweeps it: at startup, every watch interval (five
   minutes by default) and before each conversion, once it has been untouched for longer than a Job's own deadline
   and an hour. The run's artifact is deleted from GitHub, and
   the version marked consumed, only once the SIF is on the store; a consumed artifact is never converted again.
A step's failure is one line in its log, which the version's page shows as the reason (a pod that could reach the
network says which address it reached).

Why the API downloads and the Job does not: a Job that opens an archive it has not made should hold nothing worth taking
and reach nothing, and a Job that also downloaded would need a token and a network. The Job's image tag is the API's
own (a test holds the overlay's tag and the setting equal), so the fence and extract steps are the release's.

**Sizing, measured on v2ecoli's real image (15 Dec 2026).** The workflow's own steps were run on the private source at a
student branch's commit, in the pinned pixi image: the lock was byte for byte the one the cluster recorded for that
version, and the Git LFS file arrived with its real 41,647,862 bytes. The image is 3.61 GiB of layers: 3,881,246,720
bytes as a classic `docker save` writes it (uncompressed layers, what `image_bytes` reports from such a runner), 1.32 GB
from a Docker whose containerd image store keeps its layers compressed, and 1.29 GB as the artifact zip. The conversion
Job's real specification, run step by step on Docker with the pod's restrictions, took both archives to the same SIF of
1.18 GiB (the ParCa file inside it had the LFS object's sha256). The classic archive: `extract` 25 s, `convert` 59 s, the
scratch volume peaking at 11 GiB, 3.0 times the archive. The compressed one: `extract` 12 s, `convert` 124 s, a peak of
8.6 GiB, 7 times an archive whose layers apptainer has to decompress. So the cap bounds the archive's bytes, not what it
unpacks to: an image that compresses much better than v2ecoli's can unpack to more than the scratch volume holds, and the
pod is then evicted at its limit, with the generic failure reason.

The default cap of 2 GiB would refuse the first private build after its run had spent the minutes: production sets
`BUILDER_ARTIFACT_MAX_BYTES` to 5 GiB (a test holds it above that image). The scratch volume is four times the cap, 20
GiB, which is what the builds' pods are limited to (`BUILD_K8S_EPHEMERAL_STORAGE`, 20Gi), and 1.8 times the larger peak
measured; the service refuses to start with a cap that outgrows the pod's limit, so a larger image means raising both.

**Memory and CPU.** Every step has a memory limit and asks a node for its memory and CPU, and none has a CPU limit (one
only slows a step). The limits bound what an untrusted archive can make a step take of its node: the `extract` (2 GiB)
reads a zip's whole central directory, so a zip of millions of entries is stopped there and the Job fails, and the
`convert` is limited to three times the cap (15 GiB at 5 GiB), which a tree of at most the cap's size does not come
near. The figures are bounds from the sizes above, not measured peaks: the first private build's pod metrics are the
check, and an `OOMKilled` step is raised in `ARTIFACT_STEP_RESOURCES` (the convert's, by `CONVERT_MEMORY_FACTOR`).

**Until step 3, a stopgap:** an administrator makes a version of a private entry at a commit on a branch of the
entry's own repository, built in-cluster as any administrator's version is, for an entry the manifest flags `updates:
branches`. It is manual (an administrator, each commit) and goes away once step 3 ships.

## Interim: administrator builds of a private entry's branch

Until builder versions build private entries, v2ecoli's manifest entry carries `updates: branches`, so an environment
administrator can make a mash-up version at a commit on a branch of v2ecoli's own repository
([plan-entry-updates](plan-entry-updates.md), 1b) for the few people trying the workbench's remote runs on their own
commits. A version made that way is restricted to administrators; making it the default and putting the default back
(`PUT …/default` twice) leaves it visible to every holder of `repo-v2ecoli`, and the workbench runs a checkout in the
version that records its commit. Between the two calls, a run that names no version (an older workbench, the CLI, an
inferred run) gets the new version, so the administrator shares one only after gate 2, when no such run is expected.
Removed when private builder versions ship: the manifest line and this section.

What it runs, and where:

| Step | Runs the commit's code? | Where |
|---|---|---|
| Lock | yes: locking a git source runs its build backend (Context, above) | an unprivileged Job (`build_k8s._scratch_job`), as the service user, scratch only, network open, with the installation token mounted for the git fetch: `contents: read`, only the request's private repositories (here v2ecoli), short-lived; the commit's code can read it |
| Build | yes, the image's `%post` (installing the locked packages) | the clone runs unprivileged with the token; the build itself runs as root in a privileged init container (root on its node), with scratch and the definition only and no token; an unprivileged container copies the image into place (`simulation/build_k8s.py`) |
| A run | yes | HPC: `singularity run --compat --net --network none` as the service account, binding the run's `/experiment` and its work directory (`simulation/job_script.py`); no network (design/job-network-isolation, pending a cluster confirmation that unprivileged `--network none` is allowed) |

The same holds for every administrator's version today (versions made by moving a pin); the flag makes it per commit.
Its gates, kept by the administrator:

1. Before the build: read the commit's compare against the default's commit; any change to `pyproject.toml`,
   `setup.py`/`setup.cfg`, build or install scripts, or declared dependencies is read line by line, or the build is
   declined.
2. Before sharing: `compose-api environments version <mash-up> <number> --against <default>` lists every package the
   image installed differently, and its `installed` list is audited against the advisory database
   (`pip-audit -r <installed> --no-deps --disable-pip`); it is shared only if it brings no known vulnerability the
   default does not already have (the default's own findings are fixed by their own pin moves).
3. Scope: v2ecoli only; a full commit on a branch of its own repository, that branch's head or behind it (a fork's is
   refused); its private repository is read with the service's read-only App credential; a shared version reaches only
   holders of `repo-v2ecoli`; every version records its creator, note, lock and installed packages, and every run its
   version.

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
7. ~~One private builder repository for every private entry, or one per access role.~~ Decided: one per access role
   ([Private entries](#private-entries-step-3)).
8. Whether draft #611's user versions should stop being promotable too, for B6's reason.
9. ~~How step 3 hands the private package's pull credential to the HPC pull over SSH without it showing in a process
   list or a log.~~ Decided: a short-lived, read-only token on the SSH connection's standard input
   ([Private entries](#private-entries-step-3)).

## Verification

- Each step's PR: its tests, including one that would have caught the problem it fixes.
- Coverage: build every entry the route admits at its default branch's head, read its classes back, run one composite;
  report it as "N of 56", each failure named.
- Live, after the release: an administrator and a builder each build and run a commit of a tested entry and of a
  conda-engine one (and of a listed one, if admitted); a signed-in user without the role is told to ask for it.
