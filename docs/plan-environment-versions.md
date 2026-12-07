# Environment versions: locked, built and chosen through the API

**Status (2026-10-25): steps 1–5a merged (#369–#375, 0.7.41; read-back of a shared image in 0.7.42). The open parts
(5b's solver check, 6, and the shared uv build path) are superseded by
[plan-environment-composition](plan-environment-composition.md): environments composed from curated entries, built
with pixi, certified by compliance composites.** One PR per step, merged with a merge commit; each PR updates the table below. A
merge deploys nothing by itself: the next release's image ships it (CLAUDE.md, "Deploys are GitOps").

| Step | What | State |
|---|---|---|
| 1 | This document | merged (#369) |
| 2 | `environment` and `environment_version` tables; today's two environments seeded as version 1 and made the defaults; one function chooses a run's version. No change in behavior | merged (#370) |
| 3 | A shared version is a **lock**: compiled by the API with uv, its hash the identity; the definition installs from it | merged (#371) |
| 4 | Creating versions through the API (refresh, prebuilt registration), with the lock diff, the installed packages and the interfaces recorded; the admin role | merged (#372, #373, #374) |
| 5 | Choosing them: `environment_version` on runs, required on suite runs; recorded on every simulation and suite run | 5a merged (#375, 0.7.41); 5b: the web app pages are built in [plan-webapp-admin](plan-webapp-admin.md) (steps 5, 5c and 6, 0.7.59–0.7.60) except the suite page's version picker; the solver check is superseded |
| 6 | Retire the hard-coding: `PREBUILT_SIMULATORS`, `shared_image()`, the committed interface manifests | |

This is the first concrete step of the epoch-2 environments plan
([#317](https://github.com/biosimulations/compose-api/pull/317), `docs/plan-environments-epoch2.md`, proposed). It
takes **EV0**'s word (*environment version*, not *simulator*), a first form of **EV1** (identity is a lock hash,
compiled with uv until EV2's pixi workspace exists), and **EV12**'s registration and versioning. Publishing (epoch 1's
phase 5, EV12's push by digest) stays deferred.

## Why

libvcell 0.0.24 (2026-10-25) fixes `sbml_to_vcml` on SBML with a namespaced annotation, the cause of six vcell
failures in biomodels-curated-300 run 3. Production could not use it without a compose-api code change and a
release, though nothing in compose-api had changed:

- **The shared environment is compiled into the code.** `simulator_registry.json` and the pinned pbest produce one
  Apptainer definition, and its md5 is the environment's identity. Five places compute it (`handlers.run_simulation`,
  `builds.environment_definition`, `registry/environments.shared_image()`, `registry/generate.py`,
  `routers/simulations.py`).
- **A prebuilt environment is a deployment setting** (`PREBUILT_SIMULATORS` in `api.env`).
- **There is no other version to choose.** A run uses exactly the definition the running code generates. Building
  again does nothing: `POST /registry/environments/{name}/build` builds that same definition, and images are
  write-once (plan-environment-builds E4).
- **The identity does not describe the contents.** The definition pins top-level packages only
  (`pip install 'pyvcell[native,ode]==0.5.2'`); libvcell, numpy, process-bigraph and every other transitive package
  are resolved on the day of the build. So a transitive fix cannot arrive without editing the definition, an image
  rebuilt after a loss differs from the one it replaces, and CI's Docker build for the interface manifests can
  resolve differently from the cluster's SIF (EV1's complaint, met in practice).

**Outcome:**
- **An environment version is a database record**, created through the API: no PR, no release, no deploy.
- **Its identity is what it installs.** A refresh whose lock comes out the same is the same version.
- **Every run records its version**, and a suite run names its versions explicitly. A suite's environment is then
  independent of the compose-api release that invokes it.
- **Implicit builds stay** (strategy decision 5's per-composite resolver depends on them), gated by the registry, not
  by who asks.

## Decisions

| | Decision | Why |
|---|---|---|
| V1 | **An environment version is a database record**: environment, number (`registry_env@2`), state, its simulator row (definition text and hash, through which its images and builds already hang), and for a shared version its lock | the code stops deciding what runs; old versions stay runnable because their definition is stored, not regenerated |
| V2 | **A shared version's identity is the sha256 of its lock.** The API compiles it with uv (`uv pip compile --python-version 3.12 --python-platform x86_64-manylinux_2_28 --exclude-newer <resolved_at>`) over the spec (the libraries plus pbest at its tag) as one resolution; the definition installs from it with `uv pip sync`. Conda packages (readdy), apt and the base image still float; what was installed is recorded from the image | EV1 in its first form: deterministic PyPI contents, a diff before any build, and no new version when nothing changed. EV2's pixi workspace can replace the compiler later without changing the record |
| V3 | **A prebuilt version is an image by digest**, registered through the API | `PREBUILT_SIMULATORS` was a deployment-time version pointer; it becomes a record like the shared ones |
| V4 | **Each environment has a default version**, used only when a request names none (pbest, `/simulation/run`). A suite run always names its versions, and they are stored on it | reproducible suites and comparisons across versions (run 3 on @1 against run 4 on @2); old clients keep working |
| V5 | **The registry is the trust gate, not the caller** (below) | keeps implicit builds for the per-composite resolver; gates only what no review has seen |
| V6 | **A version records its runtime contract**: the interface between the job script and the image (pbest `main.py` arguments, the `PBG_*` variables). compose-api refuses a version whose contract it does not support | what makes "independent of the compose-api release" safe in both directions |
| V7 | **What a version provides is read from it, once, at build**: installed packages (`pip freeze`, `micromamba list`) and interfaces (`pbg-interfaces/1`, the pinned describe script) are written beside the image and stored on the version | the committed manifests describe the one image the code deploys; with many versions, each carries its own |

## Authorization

A build runs package code as root in the privileged build pod (plan-environment-builds E7); every run then runs that
code on HPC as the service user; a build costs about 20 GiB of scratch and minutes. Reviewed registry entries
(`manifest.yaml`, and `simulator_registry.json` for the shared bundle) carry the review, so the rule follows where a
version's inputs came from:

| Action | Inputs | Who |
|---|---|---|
| **Implicit build**: a run's version has no image yet (today's case), or, later, the per-composite resolver needs a spec with no ready version | registry-derived | **any submitter, anonymous included**, within the submission queue's caps (`submission_max_preparing`) |
| **Reuse**: a run naming no version gets the default; later, the resolver takes the newest ready version of the same spec | none | any submitter; the version is recorded on the run |
| **Refresh**: the same spec, resolved today (the libvcell case) | registry-derived, new transitive code | **admin** |
| **Custom libraries**, not derived from the registry (`origin = custom`) | unreviewed | **admin only, and only on the privileged builder.** Offering it to users needs an unprivileged builder (rootless Apptainer, or CI); out of scope |
| **Register a prebuilt image** (replaces the `api.env` PR) | an arbitrary image | **admin** |
| **Register a user version**: an image the environment's own repository's CI built from a commit on any branch | unreviewed, its provenance proven | **a builder** (`environment_builder_role`, or an admin; [plan-builder-versions](plan-builder-versions.md) B1), for an environment that declares `user_builds`, while the service names that role; runnable by its creator alone until an admin makes it the default ([User versions](#user-versions)) |
| **Build a branch's commit from source**: an entry flagged `updates: branches` moved to any commit of its repository, alone or in a mash-up of exactly some entries ([plan-entry-updates](plan-entry-updates.md), step 1b) | unreviewed code, as root in the privileged build pod | **admin only**; runnable by its maker and the other admins until an admin makes it the default |
| **A builder version** ([plan-builder-versions](plan-builder-versions.md)): a commit on a branch of a registry entry's own repository, built on GitHub's runners (`POST /registry/mash-ups/versions`) | unreviewed; the person vetted | **a builder** (`environment_builder_role`, on a service with a builder repository); seen and run only by them and environment administrators, never a default |
| **Set the default; retire a version** | | **admin**; a user or builder version's creator may retire it once it is ready or failed |

*Admin* is a new setting, `environment_admin_role`, matched against `principal.roles`; the role must exist in the
Auth0 tenant (auth0-pulumi). Until it is set, the admin actions answer 403 and the service behaves as today.

## User versions

**Status (2026-12-03): built, off until a release sets `ENVIRONMENT_BUILDER_ROLE` (people, not anyone signed in: [plan-builder-versions](plan-builder-versions.md) B1).** The unprivileged builder the
custom-libraries row asks for is the environment's own CI: a user who changes a workspace's model on a branch gets an
image of that commit without an administrator, and runs it here without waiting for one
(vivarium-workbench's "Commit and build"). Nothing about it runs privileged here: a prebuilt version's definition is
just `Bootstrap: docker` / `From: <image>` (`simulation/prebuilt.py`), and the read-back Job is unprivileged
(`simulation/build_k8s.py`).

- **Which environments.** A prebuilt environment opts in, reviewed, in `registry/environments.yaml`:
  `user_builds: {repository: <owner>/<repo>, workflow: .github/workflows/compose-image.yml, image: ghcr.io/<owner>/<image>}`
  (`workflow` is that by default).
- **The request** is the one an administrator makes, `POST /registry/environments/{name}/versions {image, note?}`,
  the image by digest in `user_builds.image`. An administrator's request is unchanged: it is not looked up.
- **The proof** (`environments/provenance.py`); both, or 422 with the reason:
  1. the image's `org.opencontainers.image.revision` label (an index: its linux/amd64 image's), read anonymously from
     ghcr.io, every manifest and config checked against its digest, is a full commit;
  2. GitHub's attestations of the digest (`GET /repos/{repository}/attestations/sha256:…`) include SLSA build
     provenance v1 whose subject is `user_builds.image` at the digest, signed with a certificate Sigstore issued to
     GitHub Actions, on a GitHub-hosted runner, for `repository`'s `workflow` (the workflow that ran: a reusable one's
     caller) at that commit. sigstore-python verifies it against Sigstore's public-good trust root, read from
     Sigstore's TUF repository at most once a day, so a key rotation needs no upgrade here.

  When GitHub, ghcr.io or Sigstore's TUF repository cannot be asked, 502. Either way nothing is recorded.
- **What it proves is provenance, not review**: the image was pushed and attested by a run, on GitHub's runners, of
  that workflow file as it stood at that commit of that repository. It proves neither review nor what the workflow
  did: anyone who can push a branch to the repository can change the workflow on that branch and make such an image.
  The trust is in who may push there. So a user version is **`restricted_to` its creator** (a column on
  `environment_version`). To anyone else it does not exist: every route that names it, or the simulator it is (its
  image, build, build status and log), answers 404 as for one never made; it is not listed (versions, simulators,
  the runs filter); and a run that names it is refused with "there is no version". Administrators see and run it. A
  run that names no version never gets it, because it is never a default.
- **The same image again:** its creator's request answers their version (200), and starts its pull again if it
  failed. Another user's version of it is a 409. A version that is everyone's already is answered as it is (200),
  with nothing started in it.
- **Making it everyone's:** an administrator's `PUT …/default` clears `restricted_to`. Until then its creator may
  retire it, once it is not building.
- **Cap:** at most `user_versions_building_max` (2) of a caller's versions are building at once. A request that would
  start a pull (a new version, or the caller's failed one) is refused with 429 until one is ready or failed. It is
  counted before GitHub is asked, and again as the version is made or started, under a lock on the caller, so
  requests at the same moment cannot pass it together. Retiring a building version would not stop its pull, so its
  creator cannot retire it while it builds.
- **Runs** name it: `environment=<name>&environment_version=<n>`, also while the environment has no default (one
  only users' versions have reached). They are a prebuilt image's: no compliance cases, and its classes are not
  looked up in the registry. A run its creator makes public shows the version's number in its
  `environment_version` label; the version itself stays theirs.
- **`GET /auth/me`** reports `environments:build-own` to a builder (and to an environment administrator) while the
  service names the role.
- **Turning it off:** an empty `ENVIRONMENT_BUILDER_ROLE` in `kustomize/config/compose-api-rke/api.env`, released. Callers
  who are not administrators are then answered 401/403, as before, and before their request's body is read. Versions
  already made stay their creators' (administrators can retire or promote them). Removing an environment's
  `user_builds` stops new ones for it alone.
- **Limits:** public repositories and images only. A private repository's attestations need GitHub Enterprise Cloud
  and GitHub's own Sigstore instance, and its image a registry credential this service does not hold. The repository
  is matched by the name its certificate records, as `environments.yaml` names it; a renamed repository needs its
  `user_builds` changed with it.
- **What the workspace's workflow does** (viva-template ships one): on a GitHub-hosted runner, build linux/amd64 with
  `org.opencontainers.image.revision=${{ github.sha }}`, push to `user_builds.image`, and run `actions/attest`
  (v4; SLSA build provenance is what it makes when given no predicate) with `subject-name: <user_builds.image>` and
  `subject-digest:` the pushed digest (`id-token: write`, `attestations: write`, `packages: write`).

## The model

```text
environment          name, kind (shared | prebuilt), python (entry command), default_version
environment_version  environment, number, state (resolving | building | ready | failed | retired),
                     simulator → definition, hash, images, build runs (epoch 1)
                     shared:   spec (libraries, pbest ref), origin (registry | custom), resolved_at,
                               lock (text), lock_sha256 (the identity)
                     prebuilt: image (ref@sha256)
                     installed (text), interfaces (pbg-interfaces/1), runtime_contract,
                     created_by, created_at, note,
                     restricted_to (a user version's creator: whom it is runnable by, until it is a default)
simulation           + environment_version   (and the label environment_version)
suite_run            + environment_versions  {environment: version}
```

## API

- `POST /registry/environments/{name}/versions` (admin)
  - **Shared**, body `{resolved_at?, libraries?, note?}`: compiles the lock (defaults: now, the repo's
    `simulator_registry.json`). An identical lock answers the existing version (200). Otherwise a new version, its
    build started through `handlers.ensure_image` (201). `?dry_run=true` answers the lock and its diff against the
    default without creating anything.
  - **Prebuilt**, body `{image: <ref@sha256>, note?}`: pulled through the existing pull path; a Kubernetes Job runs
    the image's `python` with the describe script.
- `GET /registry/environments/{name}/versions[/{n}]`: state, lock, installed packages, interfaces, and a package
  diff (`?against=<n>`).
- `PUT /registry/environments/{name}/default` and `POST …/versions/{n}/retire` (admin; a user version's creator may
  retire it once it is not building). A retired version refuses new runs; its images are kept (E4).
- A **user version** is made by the same `POST …/versions`, by a builder ([User versions](#user-versions)).
- The existing `…/build` and `…/images` act on the default version.
- **Runs:** `/simulation/run` and `/sedml/run` take an optional `environment_version` (`registry_env@2` or an id);
  `POST /suites/{name}/run` requires `environment_versions`. A SED-ML solver maps to its environment
  (`solvers.yaml`), then to the version named for it. Comparison pages show each member's version.
- **CLI** (every operation needs a command): `environments versions | create | default | retire`.

## Steps

2. **Tables and seed.** The tables and columns, one idempotent alembic revision
   (`tests/common/test_migrations.py`). One function, `environments.versions.version_for`, replaces the places that
   computed a run's definition (`handlers.run_simulation`, `builds.environment_definition`, the registry's
   environment routes). It returns the version of the deployment's own definition (the shared library list, or a
   prebuilt simulator's pin in `PREBUILT_SIMULATORS`), made the environment's default, so runs use the same images
   as today.
   *As built (#370):* there is no seed at startup. A version is created, as the next number, the first time a run
   (or an environment route) needs that definition, under a per-environment advisory lock. This has the same effect
   and also covers runs that never pass through the lifespan. A deploy that changes a pin adds a version, and a
   rollback makes the earlier version the default again. `shared_image()` and `registry/generate.py` still compute
   the shared image on their own, for the committed manifests, until step 6.
3. **The lock.** compose-api owns the definition template (moving it from pbest's `generate_container_def_file`, as
   strategy decision 1 absorbs pbest): base image, micromamba with the conda pins, then `uv pip sync` of the lock
   into the runtime environment. `compose_api/environments/lock.py` compiles; `definition.py` renders. Nothing
   changes until a version is created.
   *As built:* `uv pip compile` for Python 3.12 on `x86_64-manylinux_2_28`, over the PyPI libraries plus
   `pbest @ git+…@<tag>` (one resolution, where the image used to make two), with `--exclude-newer`. The lock is
   written into the definition (a heredoc), so the simulator's hash changes exactly when the lock does. The
   definition installs with `uv pip install --no-deps`, not `uv pip sync`: sync would remove the conda packages.
   Conda comes first (`micromamba create … python=3.12 readdy=2.0.13`), then the lock, so the lock decides every
   PyPI package; readdy's conda build for 3.12 needs `numpy>=2.3.2,<3`, which the lock meets (2.5.4 on
   2026-10-25). The runscript is pbest's, unchanged (runtime contract 1, tested). On 2026-10-25 the registry spec
   locks 125 packages in about 1.5 s, `libvcell==0.0.24` among them, and a cross-platform dry run
   (`uv pip install --dry-run --python-platform x86_64-manylinux_2_28`) finds a distribution for each. Preview with
   `uv run python -m compose_api.environments.lock [--resolved-at …] [--definition]`.
4. **Creating versions.** The routes and the admin role. The build Job's privileged container also runs
   `pip freeze`, `micromamba list` and the describe script with `apptainer exec` against the new SIF, and the copy
   container moves `<hash>.installed.txt` and `<hash>.interfaces.json` beside it; recording the image stores them
   on the version and marks it ready. The prebuilt describe Job. Client, spec, CLI.
   *As built, 4a:* `GET /registry/environments/{name}/versions[/{number}]` (public);
   `POST …/versions/preview`, `POST …/versions`, `PUT …/default`, `POST …/versions/{number}/retire`, behind
   `environment_admin_role` (401 anonymous, 403 otherwise; 403 for everyone while the setting is empty). Creating
   answers 201 with the version `building` and builds its image in the background through `handlers.ensure_image`
   (then `ready` or `failed`); the same definition again answers 200 with the existing version, and restarts a
   failed one's image. A version never becomes the default on its own. `environment.default_source` (revision
   `8f4b2d6e3a71`) records who chose the default: `deployment` (step 2's adoption, which continues) or `api`, which
   the deployment's definition no longer overrides. A library list other than the registry's makes an `origin =
   custom` version. A prebuilt version is an image by digest only. CLI: `environments versions | version | preview |
   create | default | retire`. Creating is a submission in the client (sent once); preview and retire may be retried.
   A prebuilt environment still needs its name in `PREBUILT_SIMULATORS` for runs to be accepted (step 6).
   *As built, 4b:* when the Kubernetes build Job builds a simulator that an environment version names, its privileged
   container then runs the new image with the environment's own Python (`apptainer exec --bind /work …`, the command
   `environments.yaml` gives): a standard-library script lists its Python distributions, and the pinned describe
   script (fetched once by the API, carried in the Job as base64 like the definition) describes the environment's
   module roots. Both are best effort: a failure leaves that file out and never fails the build. The copy container
   places them beside the SIF as `<hash>.installed.txt` and `<hash>.interfaces.json`
   (`hpc_utils.get_image_inspection_file`). They are stored on the version when an administrator's build finishes,
   and otherwise the first time a ready version without them is read (`environments/contents.py`), so a version a run
   built gets them too. A build that no version names (`/registry/simulators/{id}/build`) reads nothing back.
   *As built, 4c:* a prebuilt version is pulled, not built, so a Job of its own reads it back
   (`build_k8s.inspection_job`): the image itself, unprivileged, as the service user, with no service account token
   and nothing mounted but an `emptyDir`, runs the same two scripts with its environment's Python and prints the
   files between markers; the API reads the pod's log (`read_inspection_log` trusts only a log that reached its end
   marker) and stores them. It runs once an administrator's prebuilt version is ready, and on request:
   `POST …/versions/{number}/inspect` (admin; 409 without the `k8s` build backend), CLI `environments inspect`.
   *Later (2026-10-25):* the same route reads a **shared** version's image again when it is ready, for one built
   before builds read images back (registry_env@1, adopted from the deployment). `build_k8s.reread_job`: the service
   user copies the SIF from the store (mounted read-only) into the work volume, the privileged container runs the
   build's own `inspect_script` seeing only that volume, and the service user places the two files beside the SIF.
   A preview whose default has no lock compares with the packages its image installed (`against_basis:
   "installed"`); a package installed from git shows its version there, and its URL in the lock.
5. **Choosing versions.** The run parameters, the suite requirement (`sedml-suites.yml` passes repository
   variables), the simulation column and label, `solvers.yaml` checked against the chosen version's interfaces, and
   the web app's environment page listing versions with their diffs.
   *As built, 5a:* `/simulation/run?environment_version=<number>` (of the environment `simulator` names, else the
   shared one), checked before the upload is read (400 for a version that does not exist, is retired or failed; one
   still building is accepted and waited for, like any image). `/sedml/run` and the BioModels and biosimulations.org
   run routes take `environment_version=<environment>@<number>|<environment>@default` (repeatable), resolved once
   against the chosen solvers' environments before anything is submitted; an environment not named runs at its
   default. `POST /suites/{name}/run` **requires** `environment_version`: every environment the suite's solvers use
   must be named, or `default` given (each at its default); `suite_run.environment_versions` (revision
   `9a5c3e7f1b42`) stores them as numbers, `@default` resolved when the run starts, and the worker submits every
   source in them (a resumed run keeps them). Every run is labelled `environment_version=<environment>@<number>`. The
   web app's Run button sends `default`; `sedml-suites.yml` sends the repository variable
   `SUITE_ENVIRONMENT_VERSIONS` (space-separated) or `default`. CLI: `--environment-version` on `run` (a number),
   `sedml run`, `biomodels run`, `biosimulations run`, and, required, `suites run`. Every SED-ML solver runs in the
   shared environment today; a solver in a prebuilt one would need its request's `simulator` set too.
6. **Retire the hard-coding.** `PREBUILT_SIMULATORS` (read once by the seed, then removed), `shared_image()`, the
   committed `registry/manifests/*.json` and `registry-manifests.yml` (tests use fixtures).
   `simulator_registry.json` stays as the default spec of new shared versions until EV0 retires the library list.

**First use, libvcell 0.0.24:** `POST /registry/environments/registry_env/versions?dry_run=true` (expect
`libvcell 0.0.23 → 0.0.24` in the diff), create `registry_env@2`, run the Ciliberto smoke suite and
biomodels-curated-300 on it, compare with run 3 on @1, then make @2 the default.

## Verification

- **Unit and database tests:**
  - the seed is idempotent and keeps today's hash;
  - the same spec and `resolved_at` give the same lock and the same version, and a later `resolved_at` with an
    unchanged lock answers the existing version;
  - creating a version joins an in-flight build;
  - the default is used only when a request names nothing;
  - a suite run without `environment_versions` answers 422;
  - a retired version, and an unsupported runtime contract, are refused;
  - a non-admin gets 403 on create, default and retire, while an anonymous run whose default image is missing still
    starts the implicit build;
  - a refresh never moves the default.
- **The build Job's shape:** the freeze and describe steps are in its script, and the copy container moves their
  files.
- **Live after step 4:**
  - registry_env@2's lock shows `libvcell==0.0.24`;
  - its interfaces equal @1's apart from package versions;
  - BIOMD0000000056 imports on it.
- **Live after step 5:**
  - the Ciliberto smoke suite, then biomodels-curated-300 on @2, with the six jsbml import failures of run 3 gone;
  - @2 made the default.

## Out of scope

Publishing images to a registry (EV12's push), the pixi workspace (EV2), the per-composite resolver (EV4), the
`simulator` → `environment` renames in the API (EV0 migration step 1 is partly this; the renames are their own PRs),
an unprivileged builder, and garbage-collecting old versions' images.

**Later: authorization as declarative policy.** The admin role here is one more hand-written check, beside
`authorization.py`'s `can_read` / `readable_clause`. The maintainer's direction (2026-10-25) is to consider the Oso
library for declarative rules that SQLAlchemy enforces in queries (Oso's data filtering), so a new route or query cannot
leak what a caller may not see. Not part of this plan; a plan of its own when owners are stamped (plan-observability
step 5).
