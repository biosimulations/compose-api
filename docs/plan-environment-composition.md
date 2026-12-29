# Composed environments: built by compose-api from curated entries, certified by compliance composites

**Status (2026-10-26): the active plan. Steps 0–5 merged; step 6 finishing (registry_env@5, suite run 5); step 7's decisions confirmed (D7.1–D7.10); 7a next.**
- One PR per step, each merged with a merge commit; each PR updates the table below.
- This plan supersedes the open parts of [plan-environment-versions](plan-environment-versions.md): step 5b's solver check, step 6, and the shared uv build path.
- The rest of that plan stays: versions as database records, defaults, retirement, read-back, every run recording its version, suites naming theirs, the admin role, and the prebuilt kind.

| Step | What | State |
|---|---|---|
| 0 | This document | merged (#382) |
| 1 | Manifest entries declare how they install; environments declare their member entries | merged (#383) |
| 2 | The runner (runtime contract 2), in place of pbest's | merged (#384) |
| 3 | pixi: generated from entries, locked in an unprivileged Job; the definition that installs the lock | merged (#385) |
| 4a | Environments get a stable id; versions and suite runs refer to it, never to a name | merged (#386) |
| 4 | Composed versions: created `resolving`, locked in the background, built, read back; exported as pixi | merged (#387) |
| 4b | The uv export (`pyproject.toml` and `uv.lock`) for a composed version that needs no conda | merged (#388) |
| 5a | Compliance checks: the generic `step-outputs-replace` check, cases kept with an entry, their evaluation; pbsim-common's first cases | merged (#389) |
| 5b | Compliance runs: after a build, each member entry's cases run in the version; levels recorded per entry and version; API and CLI | merged (#390) |
| 5c | Admission by what the version certifies: a refused component, a failed entry, members only | merged (#391) |
| 6 | registry_env migrates to a composed version on a current process-bigraph | done: @5 (0.7.50) the default since 2026-10-26, suite run 5 without regressions |
| 7a | Runs name an environment or have one inferred; environments listed from the database | merged (#415, #416) |
| 7b | Implicit mash-ups, proven with viva-basic-processes | done: #417–#419 (0.7.51), #421 (0.7.52); live 2026-10-26 |
| 7c | viva-pde-particle as a composed entry: the PDE + particle + ODE mash-up | done: #448–#450, #452 (0.7.63, 0.7.64); live 2026-10-27, run 8816 in `mash-05956395cf@2` |
| 8a | Versions come from the database only: the deployed (pbest) definition, `simulator_registry.json`, `shared_image()` retired | merged (#424), 0.7.53 |
| 8b | Prebuilt images by their versions, not `PREBUILT_SIMULATORS` | merged (#426), 0.7.54; the `api.env` line goes with 8c |
| 8c | Interface manifests from each environment's default version, not committed files | merged (#428), 0.7.55 |
| 8d | The shared uv path, `preview` and custom library lists retired | merged (#430), 0.7.56 |
| 8e | pbest's types vendored; compose-api no longer depends on pbest | merged (#432), 0.7.57 |

## Why (2026-10-25)

**The install list misrepresented what ran.**
- A refresh preview of registry_env, compared with @1's packages as read back from its image, showed the mismatch.
- `simulator_registry.json` pins tellurium 2.2.11.1 and python-copasi 4.46.300, but @1 ran 2.2.13.1 and 4.48.311. pbest's old definition had installed the pins, then let other packages' dependencies upgrade them.
- A refresh would have *downgraded* both and dropped h5py, sympy and others.
- The list never said why a package is there or what it provides. Its upstream, `biosimulations/registry`, has been archived (2026-10-25).

**pbest holds the engine back.**
- The image runs pbest's `main.py`, and pbest pins `process-bigraph==1.0.5` and `bigraph-schema==1.0.14` exactly.
- Every viva-\* repo needs process-bigraph ≥1.4 to ≥1.9.1, so nothing can be combined with registry_env.

**The environment versions work was a detour from the original plan.**
- Strategy decision 5 said: one locked environment per composite, built from curated, pinned entries; common combinations cached; conflicting components split across containers. registry_env was "the first bundle, and a stopgap".
- The epoch-2 plan ([#317](https://github.com/biosimulations/compose-api/pull/317), EV0–EV16) worked it out: pixi, islands, curation per island.
- [plan-environment-versions](plan-environment-versions.md) versioned the stopgap rather than building the resolver. Its version records, defaults and read-back stay useful.

**Only viva-pde-particle is environment-shaped today.**
- It has a `pixi.lock` covering conda and PyPI, a frozen build, and CI that runs compose-api's Apptainer contract before publishing.
- Its own runner (`compose_runner.py`) answers the same command line compose-api gives prebuilt images, without pbest.
- The other viva-\* repos are plain packages with loose floors, mostly unlocked. fenics and smoldyn need conda dolfinx, or a Smoldyn built from source, which pip cannot supply.

## Decisions (Jim, 2026-10-25)

- **C1. compose-api builds environments.**
  - Spreading runtime dependencies across several repos that must move in lockstep is the failure to avoid.
  - One builder means one solve per environment, and the lock is recorded on its version.
  - Owners' images by digest (the prebuilt kind) remain a second kind.
- **C2. An environment is pixi, generated from manifest entries.**
  - Each entry declares how it installs: a PyPI pin, or a git repository at a commit, with extras, plus any conda requirements (dolfinx, a C++ engine).
  - An environment is a set of entries. compose-api generates its `pixi.toml`, locks it and builds the image.
  - This is EV0 (the registry is the only input), EV1 (identity is the lock, then the digest) and EV2 (pixi; conda supplies anything that links MPI, PETSc, HDF5 or BLAS; PyPI supplies self-contained wheels).
- **C2a. pixi builds every image; uv is an export.**
  - There is one lock format, one template and one identity rule. pixi resolves PyPI packages with uv itself.
  - Every version publishes `pixi.toml` and `pixi.lock`.
  - A version with no conda requirements also offers a generated `pyproject.toml` and `uv.lock` for local `uv sync`. They are resolved with exact pins from its `pixi.lock`, and offered only if uv arrives at the identical set.
- **C3. Compliance tests live with the registry entry.**
  - **A component that fails a generic check is refused on its own** in that version (Jim, 2026-10-25), not its
    whole entry. The entry's level comes from its cases.
  - What is certified is the *process class* that wraps a library (`CopasiUTCStep`), not the library: COPASI's and tellurium's own suites test only themselves.
  - Each entry carries small composites (`.pbg`) with inputs, expected outputs and pass/fail criteria: tolerances, reference tables, invariants.
  - **Generic interface checks** apply to every component, for example: a step fired twice leaves its latest result (the overwrite bug of pbsim_common#21); its ports resolve.
  - A package's own unit tests are extra evidence, not required.
  - After each build, compose-api runs every member entry's composites on the new image and records the entry's level *for that version* (EV5). Levels are computed, not asserted.
- **C4. registry_env migrates first.**
  - No new version on the uv path: libvcell 0.0.24 arrives in registry_env's first composed version.
  - This needs pbsim-common and biosim-toolkit on process-bigraph ≥1.9.1 (EV3). pbest leaves the image.
- **C5. On-demand mash-ups, this round.**
  - A run whose composite uses entries from several environments is resolved to the set of entries it needs.
  - It reuses a ready version that covers them, or creates a mash-up named by its sorted entries and builds it implicitly. The inputs are registry-derived, so anyone may trigger it (V5 of plan-environment-versions), within the submission queue's caps.
  - A conflict (`pixi lock` refuses) is reported to the submitter with the packages that conflict.

### Identity: environments, versions, mash-ups (Jim, 2026-10-25)
- **An environment's identity is its database id.** Its name (`registry_env`) is what requests and pages use, and it
  may change; nothing stores it as a reference:
  - every version refers to its environment by `environment_id`;
  - a run records its `environment_version_id`;
  - a suite run stores the ids of the versions it ran in.
  `env@n` is accepted as input and resolved to ids when a run or suite run is recorded. A run's `environment_version`
  label is a snapshot of the name at run time, for search, not a reference. (PR "environment ids", before step 4.)
- **What a named environment's versions share** is its declared composition (its `entries`). They differ in pins and
  resolution date. A version is identified by its lock hash, then its image digest.
- **A mash-up is an environment of its own, whose identity is its exact set of entries.** Its name is derived from
  that set (`mash-<hash>`). Two mash-ups with different sets are different environments.
  - Giving one a curated name is a rename.
  - Adding an entry makes another environment, never a version of the same one.
  - Mash-ups are never versions of a named environment: version creation takes no `entries` override.

### Choosing an environment for a run (step 7, proposed 2026-10-25)
1. **A named environment, or a named version, is used as given.** It is refused (400, listing what is missing) if it
   lacks a component the document uses. Suite runs always name theirs.
2. **Otherwise the service infers what the run needs:** the document's addresses mapped to entries through their
   module roots, plus the libraries those entries `require` (a manifest field added in step 7).
3. **It reuses a ready environment that covers that set** (a superset will do): named environments before mash-ups,
   then the smallest set, then that environment's default version.
4. **If none covers it,** the service creates a mash-up of exactly that set and builds it implicitly, the run waiting
   in the queue. Every entry must be `tested` or higher.
5. **If the entries cannot share an environment,** the request is refused with a 409 and pixi's explanation.
6. **Every run records the version it got.** An inferred choice can change later; to reproduce a run, name that
   version.

### Step 7's decisions (Jim, 2026-10-26: D7.1–D7.10 confirmed as recommended)

**What exists today, which step 7 starts from:**
- A run names a prebuilt image (`simulator=`) or goes to `registry_env`, with an optional `environment_version=`. No
  request can name a composed environment other than `registry_env`.
- The environment list (`GET /registry/environments`, the webapp) comes from `environments.yaml`, not the database.
- Only three component entries can be composed and are `tested`: pbsim-common, pb-multiscale-actin and
  biosim-toolkit, all three already in `registry_env`. viva-pde-particle is a prebuilt image with no `install`; the 48
  catalog entries are `listed`. So inference alone would always choose `registry_env`, and a mash-up needs a new
  composable entry before one can be built at all.
- viva-pde-particle's image carries no pbsim-common: its 14 classes are all `viva_pde_particle.*`. A document putting a
  UTC step beside its PDE and particle processes is the motivating mash-up (7c).

**Decisions:**
- **D7.1 A run names its environment, or has one inferred.** `/simulation/run` takes `environment=<name>` beside
  `environment_version=<n>`. `simulator=` stays as an alias for a prebuilt environment for one release. With neither,
  the environment is inferred (D7.2–D7.4). SED-ML runs are unchanged: each solver names its environment in
  `solvers.yaml`, and suites name their versions.
- **D7.2 Inference maps addresses to entries.** Each address goes to the entry whose module root contains it (the
  longest root wins). A component entry may list the library entries it needs in a new `requires` field (pbsim-common:
  tellurium, python-copasi, pyvcell, libvcell), which join the set. An address under no entry is refused (400), as
  today. An entry with no `install` (a prebuilt image's) can only be served by its own environment: a document mixing
  it with other entries is refused (409, "<entry> cannot be composed yet").
- **D7.3 Reuse before build.** Among environments whose default version is ready and whose entries cover the set (a
  superset will do): named before mash-ups, then the fewest entries, then the name. The run takes that environment's
  default version, and admission uses that version's standing (step 5c), as now.
- **D7.4 A mash-up is created when nothing covers the set.** Every entry must be `tested` in the manifest. The lock
  runs while the request waits (about 15 s), so a conflict is a **409 with pixi's explanation** before anything is
  recorded. The build and the compliance runs follow in the background. A mash-up that combines separate entries is held:
  the run is refused (409), and no run uses the version until an environment administrator makes it the default
  (`PUT /registry/environments/{name}/default`). One entry with the `library` entries it `requires` (a component and its
  engines) combines nothing: its mash-up is the default at once, and the run waits in
  the queue until its image is ready, as a run on a new version of `registry_env` would.
- **D7.5 Who may cause a mash-up build.** Only a signed-in caller, while anyone may *use* a mash-up that
  has a default version. A build runs registry code as root on the privileged builder for a few minutes, so an anonymous request
  should not be able to start one; C5 said anyone, so this narrows it. At most two implicit builds run at a time, and
  the same entry set is never built twice (the identity is the set).
- **D7.6 Naming.** `mash-<first 10 hex of sha256 of the sorted entry ids>`; the environment records its entries, and
  the pages show them. Giving one a curated name is a rename (an admin action).
- **D7.7 A mash-up's later versions.** Only its first version is created implicitly. After that it behaves like a
  named environment: an admin refreshes it with `environments create`, and runs keep taking its default until then.
  A manifest pin that moves therefore never triggers builds by itself.
- **D7.8 Garbage collection: none this round.** Each version records when a run last used it (`last_used_at`), and an
  admin retires what is idle. Automatic retirement waits for data on how many mash-ups appear.
- **D7.9 Environments are listed from the database.** `GET /registry/environments` returns every environment row, with
  `environments.yaml` adding what it knows about the declared ones (the Python command, the describe pin). A new kind,
  `mash-up`, sits beside `shared` and `prebuilt`. The webapp lists mash-ups in their own group, with their entries.
- **D7.10 Validation follows the chosen environment.** The `registry_env` bundle check (`SERVICE_BUNDLE`) is replaced
  by "the entry is a member of the environment the run will use"; admission by the version's standing is unchanged.

### What is a safe component
- An entry in `manifest.yaml`, pinned to a release or a commit, whose compliance composites pass **in the environment version that will run it**.
- A new pin starts again at `listed`. Being in an environment confers no level.
- Builds still run package code as root (the privileged Kubernetes builder), so only registry-derived entries are built implicitly. Anything else stays admin-only, as before.

## Steps

0. **This document.**
   - Pointers to it from plan-environment-versions, from strategy decision 5 and from the docs index.
1. **Entries declare how they install; environments declare their members.**
   - `manifest.yaml` entries gain `install`: `pypi` (name, version, extras) or `git` (url, commit, extras), plus `conda` (requirements).
   - Libraries that registry_env needs without providing process classes become entries of `kind: library`: pyvcell[native,ode], tellurium, python-copasi and readdy. Their pins are corrected to what @1 ran.
   - In `environments.yaml`, a composed environment lists its `entries`.
   - A loader with validation (unknown entries, a git source without a commit, duplicate packages) and tests. No change in behaviour.
2. **The runner, runtime contract 2.**
   - A module compose-api writes into every composed image. It answers `run <doc> -o <out> -n <interval>` and writes `results_<time>.pber`, process-bigraph events, and `artifact.written` events.
   - It is generalised from viva-pde-particle's `compose_runner.py`, which answers the command line compose-api already gives prebuilt images (`job_script.py`), so the job script needs no change.
   - Tested against a current process-bigraph with a small composite.
3. **pixi.**
   - Generate `pixi.toml` from an environment's entries: the common core (process-bigraph and bigraph-schema at releases), conda requirements, and PyPI or git dependencies.
   - Lock it in an **unprivileged** Kubernetes Job: the pixi image, no service-account token, nothing mounted but scratch. The lock comes back between log markers, as the inspection Job does (`build_k8s.inspection_job`, `read_inspection_log`). Dependency metadata, which can run package code, therefore never builds in the API pod.
   - A new version kind, `composed`: its spec is the entries, its lock is `pixi.lock` and its sha256.
   - The Apptainer definition bootstraps the pixi image, runs `pixi install --frozen`, then adds the runner and the runscript.
   *As built, 3 (2026-10-25):*
   - **Generation and definition:** `environments/pixi.py` makes `ComposedSpec.of(...)`, `pixi_toml(...)` and `composed_definition(...)`.
     - `exclude-newer` is the resolution date, to the second.
     - The common core and the pixi image, pinned by digest, live in `environments.yaml` under `composition`.
     - Entries declare `types`, the runner's type tables.
   - **Locking:** `build_k8s.lock_job` and `lock_composed` run in the generic unprivileged scratch Job (`_scratch_job`, now shared with the prebuilt inspection Job). A conflict comes back as pixi's own explanation (`LockFailedError`).
   - **Checked by hand in the real pixi image (Docker, linux/amd64, as the service user):**
     - registry_env's generated workspace locks: 2,782 lines, with process-bigraph 1.9.1, bigraph-schema 1.8.1, libvcell 0.0.24, pyvcell 0.5.2, tellurium 2.2.13.1, python-copasi 4.48.311, pbsim-common at `26fa156`, and readdy 2.0.13 from conda-forge.
     - `pixi install --frozen` installs that lock.
     - The runner then runs pbsim-common's `CopasiUTCStep` on process-bigraph 1.9.1 (phase_cycle, 11 points, `numeric_result` registered from pbsim-common's own table). This is an early sign for step 6.
   - **Two findings, now in the definition:**
     - `pixi install` needs the `git` executable for a git source, and the pixi image has none, so the definition installs it.
     - libroadrunner's wheel links `libpython3.12.so.1.0`, which conda-forge ships in the environment's `lib` with no rpath to it. The definition therefore puts that directory on `LD_LIBRARY_PATH`.
4. **Build, read back, record, export.**
   - Reuse the Kubernetes build Job and the read-back.
   - `POST …/versions` creates composed versions (admin), with the CLI to match.
   - `GET …/versions/{n}/export?format=pixi|uv`. The lock Job also resolves the uv form when the environment needs no conda.
   *As built, 4 (2026-10-25):*
   - **Which environments are composed:** an environment that lists `entries` in `environments.yaml`; registry_env
     now does.
   - **Creating a version** (`POST …/versions`, admin) records it at once, `resolving`. It records the spec: entries,
     core, `pixi_toml`, `pixi_image`, runner types. It has no simulator yet: `simulator_id` is nullable and the
     version gains `failure`; migration `b6d1e8f2c473`.
   - **In the background:** the lock Job runs, then the definition is made and the version gets its simulator and
     becomes `building`, then the existing build and read-back run.
   - **A version that does not resolve** is `failed`, with pixi's explanation in `failure`.
   - **A version that resolves to a lock another version already has** is `failed`, naming that version. It is caught
     by lock hash, since two dates that lock alike still differ in the workspace's `exclude-newer`.
   - **Refused for a composed environment** with a 422: `libraries`, `image`, and the preview. The preview gives way
     to comparing versions once they resolve.
   - **The read-back** enters a composed image through pixi's activation (`pixi.PYTHON`), whatever the environment's
     older versions used.
   - **Export:** `GET …/versions/{n}/export?format=pixi|requirements` is public and returns the files. CLI:
     `environments export NAME N [--out DIR]`, which writes file names only, into `--out`.
   - **Deferred to 4b:** the uv form, which needs uv in the lock Job.
   *As built, 4b (2026-10-25):*
   - **When:** after a composed version resolves and builds, if its entries need nothing from conda-forge.
   - **The project** (`environments/uv_export.py`): a `pyproject.toml` naming the entries and core as dependencies
     and constraining every other PyPI package to the version in `pixi.lock`. It is `package = false`, with the same
     `exclude-newer`.
   - **Locking:** uv locks it in the same unprivileged scratch Job (`pixi exec --spec uv uv lock`).
   - **Kept only if identical:** the form is kept only when uv's packages and versions equal pixi's, and is served
     as `export?format=uv`.
   - **Platform:** the project is restricted to `sys_platform == 'linux' and platform_machine == 'x86_64' and
     implementation_name == 'cpython'`, what pixi locked for and the image runs. Without the CPython clause, uv
     added `cffi` and `pycparser`, which are PyPy-only dependencies.
   - **Checked in the real pixi image:** registry_env without readdy and pb-multiscale-actin locks to the same 89
     packages, at the same versions, under pixi and uv.
5. **Compliance.**
   - `compose_api/registry/compliance/<entry>/` holds composites and expectations; the generic checks are shared.
   - When a version is ready, compose-api submits its members' compliance runs (label `source=compliance`), evaluates them, and stores each entry's level per version (a new `entry_level` table).
   - Admission (`validate_submission`) accepts an entry at `tested` in the version that will run.
   *As built, 5a (2026-10-25):*
   - **The generic check** (`environments/compliance.py`), `step-outputs-replace`, works from a version's interfaces
     and its entries' type tables, with no run. A step whose output ports would *add* (`float`, `integer`, `array`)
     or *append* (`list`) its result into the store, instead of replacing it, fails, with the paths that accumulate.
     Processes are exempt: their updates are changes over an interval.
   - **On today's registry_env it fails:**
     - pbsim-common's three time-course steps and `TelluriumSteadyStateStep`, which pbsim_common#21 fixes;
     - `ComparisonTool`, `MSEComparison`, `StatsTool` and `SumOfSquaresTool`, the same bug, which #21 does not cover
       yet.

     biosim-toolkit's steps already overwrite.
   - **Cases** (`registry/compliance/<entry>/<case>/case.yaml`, with the document and the files it reads) expect
     `rows`, a `value` at a time, or agreement with a `reference` CSV.
   - **pbsim-common's first two cases:** `CopasiUTCStep` and `TelluriumUTCStep` on the public phase-cycle model,
     against COPASI's own report at t = 0, 2, …, 10. Both passed in the real pixi image on process-bigraph 1.9.1, run
     by the runner from an omex as step 5b will.
5b. **Compliance runs.**
   *As built (2026-10-25):*
   - **When:** once a composed version is ready and read back, `compliance_runs.start` submits each member entry's
     cases through the run path.
   - **What a case run is:** an omex of the case's document and files, run in *that* version (`environment_version`
     is its number), queued as `compliance:<environment>`, labelled `source=compliance` and
     `compliance=<entry>/<case>`.
   - **Where it is recorded:** in `compliance_run`, one row per version, entry and case.
   - **Evaluation** happens when the report is read (`GET …/versions/{n}/compliance`, public), so nothing polls:
     - a finished run's `.pber` is read from its experiment directory and checked against the case;
     - a run that did not complete is an `error`.
   - **An entry's level:**
     - `tested` when all its cases passed;
     - `pending` while any runs;
     - `failed` when one did not pass;
     - `untested` without cases.
   - **The generic checks** run at read-back. The read-back now also prints the image's type tables (`types.json`,
     from `COMPOSE_RUNNER_TYPES`), and their findings are kept on the version (`findings`, migration
     `e5a8b3d1f926`). The report lists the refused components.
   - **A run's environment variables:** an entry's `run_environment` lists the variable-name prefixes a document may
     set through its top-level `environment` mapping; the image carries them (`COMPOSE_RUNNER_ENV_PREFIXES`) and the
     runner applies the mapping before the model is imported (`docs/private-models.md` §7). Nothing else is set.
   - **Running them again:** `POST …/compliance` (admin) runs a ready composed version's cases again. The client
     sends it once and never retries it, since it submits runs.
   - **CLI:** `environments compliance NAME N [--run]`.
   - **A bug the tests caught:** the type-table script was first called `types.py`, which shadowed Python's `types`
     module for the describe script beside it. It is `type_tables.py`.
5c. **Admission by what the version certifies.**
   *As built (2026-10-26):*
   - **The standing** (`environments/admission.py`): `standing_for(environment, number)` gives the standing of the
     version a run will use, the named one or the default. It holds:
     - its members, for a composed version;
     - each entry's level, from its case runs as recorded;
     - the components a generic check refused there.
   - **Who passes it:** `/simulation/run` (registry path) and SED-ML submissions, per solver environment. Without a
     database there is no version, and the manifest alone decides.
   - **The order** (`registry/validation.py`, `_registry_reason`):
     1. a component refused in the version is refused alone, with the check's detail;
     2. a composed version runs only its own entries;
     3. an entry that **failed** its cases there is refused;
     4. one that **passed** them (`tested`) is admitted, whatever the manifest asserts;
     5. one with cases `pending` is refused until they finish (2026-11-06; it kept the manifest's level before, and a
        suite ran on registry_env@6 while the cases that failed it ran);
     6. one with no cases yet keeps the manifest's level.
   - **Read-back findings (2026-11-06):** besides `step-outputs-replace`, a module under the version's roots that does
     not import in the image fails `module-imports` (every class under it is refused), and a `solvers.yaml` solver of
     that environment whose class the image lacks fails `solver-provided` (`environments/compliance.py`,
     `import_findings`). A suite run is refused up front (409) when a version it names cannot run its solvers
     (`sedml/suite_runs.py`, `refusals`).
   - **What changes in production now:** nothing. registry_env's default is @1, which is not composed and has no
     findings or case runs. The standing starts to decide when a composed version is the default (step 6), or is
     named.
6. **registry_env migrates.**
   *Live, 2026-10-26 (0.7.43–0.7.46):*
   - **registry_env@2:** the lock Job worked on the cluster at once (15 s, a 124 KB `pixi.lock`), but the build Job
     could not start. Its definition, passed in one environment variable, exceeded Linux's 128 KiB limit
     (`argument list too long`). Fixed in #394 by gzipping the definition.
   - **@3:** a failed version's lock could not be made again; fixed in #396. Then Apptainer refused @3's
     definition: each section is read as one token of at most 64 KiB, and `%post` held the lock. Fixed (0.7.46):
     - the definition copies `pixi.toml`, `pixi.lock` and the runner in through `%files`, and records their sha256
       as labels, so its hash still follows them;
     - the build Job carries the files as a gzipped tar, in chunks of under 96 KiB;
     - a version records its runner's source when it is created, and is rebuilt with it;
     - `%runscript` runs under `/bin/sh`, which has no `source`, so it hands pixi's activation to bash.
   - **Checked before release, with real Apptainer 1.3.6 in Docker:** the build Job's own script built registry_env
     from its real lock into a 480 MB SIF (@1's is 1.0 GB), with the labels. `apptainer run --compat` with
     `/experiment` bound then ran the COPASI compliance case through the runner, and it passed.
   - pbsim-common and biosim-toolkit move to process-bigraph ≥1.9.1. pbsim_common is changed only with Jim's go-ahead.
   - Create the first composed version, run Ciliberto and biomodels-curated-300 on it, and compare with run 3. Make it the default when it holds.
7. **The per-composite resolver**, in three parts (D7.1–D7.10).
   - **7a. Naming, inferring, listing; no new builds.**
     - `environment=` on `/simulation/run` (D7.1), with the client and CLI options.
     - The resolver: addresses to entries, `requires` in the manifest (pbsim-common's libraries), and choosing a
       covering ready environment (D7.2, D7.3). With today's entries it always chooses `registry_env`, so no run
       changes; a test pins that.
     - Environments listed from the database, the `mash-up` kind, and `last_used_at` (D7.8, D7.9).
     - Validation by membership of the chosen environment (D7.10).

     *As built, 7a-1 (2026-10-26, #415):*
     - `requires` on manifest entries (pbsim-common: tellurium, python-copasi, pyvcell, libvcell), checked to name
       existing entries; an environment must list what its entries require (`spec_problems`).
     - `registry/resolver.py`: `needed_entries` (addresses to entries by module root, with what they require) and
       `choose_environment`. The shared environment wins whenever it covers the set; then the smallest offered
       environment. A set none covers falls back to the shared environment, whose validation names what is missing,
       until 7b builds mash-ups.
     - `/simulation/run`: `environment=<name>` (any offered environment; `simulator=` agreeing with it or omitted).
       A run naming no environment, no simulator and no version is inferred. `environment_version` alone still means
       the shared environment's version, as before.
     - Validation checks membership of the chosen environment (`environment=` on `find_violations` and
       `validate_submission`; the message names it).
     - Client `submit(environment=)` and CLI `run --environment`.
     - The one behaviour change: a document using only viva-pde-particle's classes, sent with no `simulator`, now runs
       in its image when the deployment offers it, instead of being refused. A test pins that every class
       registry_env provides is still inferred to registry_env.

     *As built, 7a-2 (2026-10-26):*
     - `environment.entries` (JSONB, migration `f6b2c9d4e017`) holds a mash-up's sorted entries, its identity; the
       `mash-up` kind sits beside `shared` and `prebuilt`. Declared environments keep their entries in
       environments.yaml.
     - `GET /registry/environments` lists the declared environments, then the database's mash-ups, each summarized
       from its default version (the classes its image read back, its core). The read-only version routes (list,
       one version, export, compliance) accept a mash-up's name; creating versions of one waits for 7b.
     - `last_used_at` on every version (D7.8) is read from its newest simulation, not written by each run.
     - The webapp lists mash-ups with their entries and an `info` badge; their page has no committed manifest or
       deployment image, and their classes are on each version's page.
   - **7b. Implicit mash-ups, proven with a light component.**
     - Creation when nothing covers the set: the lock in the request (409 on a conflict), the build and compliance in
       the background, the run queued behind the image (D7.4–D7.6). Signed-in only, two builds at a time (D7.5).
     - The first real member (Jim, 2026-10-26): **viva-basic-processes**, pinned by commit (`9a1a624`; it is not on
       PyPI, and its `v0.3.0` tag predates the rename and installs as `pbg-basic-processes`). Its dependencies are
       process-bigraph ≥1.4.12, bigraph-schema, sympy and numpy; on our core (process-bigraph 1.9.1, bigraph-schema
       1.8.1) it installs and provides `Clock`, `Tick`, `Intervention` (processes) and `MathExpressionStep` (a step),
       checked 2026-10-26. Raised to a manifest entry with an `install` pin and a compliance case, at `tested`.
     - Why it: its classes exchange state with an ODE, so a mash-up tests that two entries' ports fit, not only that
       they install together. The document: pbsim-common's `CopasiUTCProcess` steps an ODE, `Intervention` changes a
       species partway through, `MathExpressionStep` derives a readout; its compliance case checks the step change.
     - *As built, 7b-1 (2026-10-26):* the manifest entry (git `9a1a624`, `tested`, in no declared environment) and
       its compliance case `intervention-and-expression`: Intervention adds 2 per step to x (from 1), MathExpressionStep
       writes y = 3x + 1, Clock ticks; after five steps x = 11, y = 34, tick = 5, and x = 5 after two. Run locally through
       compose-api's runner on process-bigraph 1.9.1, the case passed. Compliance gains a `scalar` expectation (a
       plain number in an emitted row), since these stores are floats, not a `numeric_result`.
     - *As built, 7b-2 (2026-10-26):* a run can name a composed environment the deployment does not declare.
       `SimulationRequest.environment` carries a mash-up's name, and `version_for` takes its named version or its
       default from the database (`composed_version`; there is no deployed definition to adopt). `/simulation/run`'s
       `environment=` accepts a mash-up the database holds (`simulator=` with it is a 400). Admission uses that
       version's standing, so its members are admitted and anything else is refused, and the run is labelled with it.
       A version's compliance cases now name its environment, so a mash-up's run in the mash-up (before, they would
       have run in registry_env). Mash-ups are still made only directly; 7b-3 makes them from a run.
     - *As built, 7b-3 (2026-10-26):* a run naming no environment whose entries nothing covers gets a mash-up
       (`environments/lifecycle.py`, which also now holds the build, read-back and compliance steps the admin routes
       used). The resolver ranks the database's mash-ups (default ready or building) after the declared environments.
       Nothing covering, the mash-up of exactly the needed entries is made when they are composable: each says how
       it installs and each component is `tested` (a library's level gates nothing, as in registry_env). Only for a
       signed-in caller (anonymous: 401), at most two being locked or built at once (429). Its lock runs while the
       request waits, so a conflict is a 409 with pixi's explanation; its build follows in the background, and the
       version is made its environment's default at once, so runs use it while it builds. The same set is never made
       twice: a later run uses it, or is told it failed (409). Nothing is made for a run validation would refuse (an
       unsafe address, a class under no entry). An administrator makes a mash-up's later versions with
       `environments create` (D7.7).
     - *Changed since:* a mash-up that combines separate entries is no longer made the default when a run makes
       it; it is held for an administrator (D7.4).
     - *Live, 7b-4 (2026-10-26, 0.7.51):* a signed-in run of COPASI's phase-cycle step beside Intervention,
       MathExpressionStep and Clock, naming no environment, made `mash-0a364f43c1` (pbsim-common, its four engines,
       viva-basic-processes) with the lock in the request (7.9 s). It built in about a minute, the run completed
       (x = 11, y = 34, tick = 5, and COPASI's 51-point time course), and all three compliance cases passed in it
       (pbsim-common's two, viva-basic-processes' one): both entries `tested` there. A second identical run was
       accepted in 1.2 s and used the same version, with no lock and no build.
       Two findings:
       - **Nothing was read back from the mash-up's image:** `build_k8s.inspection_of` found its Python and module
         roots in environments.yaml only. Fixed: a composed version is entered through pixi and provides its own
         entries' roots. `@1` is read again through `inspect`, which now accepts a mash-up's name: after 0.7.52
         (#421) it lists 89 packages (process-bigraph 1.9.1, pbsim-common 0.1.3.dev1, viva-basic-processes 0.3.0,
         sympy 1.14.0) and 15 classes, and the generic checks find nothing.
       - **A document cannot name process-bigraph's own `RAMEmitter`:** `local:RAMEmitter` is refused as a short
         name, and no entry covers `process_bigraph`, so the live document carries no emitter (its results are its
         saved state). Compliance cases use it because they are not checked as submissions. Parked.
     - Second, later: viva-emitters (PyPI 0.4.3; `SQLiteEmitter` needs no extras). viva-torch is too heavy for a first
       test. Pinning viva-basic-processes changes nothing in vivarium-collective.
     - Live: a document using it with a pbsim-common step creates `mash-…`, builds it, runs, and a second identical
       run reuses it. A deliberately conflicting pair answers 409.
     - The webapp shows mash-ups on the environments page.
   - **7c. viva-pde-particle as a composed entry: the PDE + particle + ODE mash-up.**
     - *Parked 2026-10-26* as blocked on vivarium-collective changes: Smoldyn is compiled from a patched submodule
       while the image builds (`build-smoldyn`), and some dependencies track `main` branches.
     - *Amended 2026-10-27, after a local test:* neither block needs vivarium-collective.
       - Smoldyn's fork is **`virtualcell/Smoldyn`** (branch `pyhybrid`, commit `e86d552`).
       - viva-pde-particle installs unchanged from git at a commit (`65f9a62`, with the `reference` extra).
       - Of the `main`-tracking dependencies, viva-superpowers, viva-workspace and viva-catalog are for its workbench
         and research environment only: the package imports none of them. vcell-fenics (virtualcell) and
         investigation-contracts are pinned at commits already.

     **The local test (2026-10-27, Docker, linux/amd64).**
     - **The Smoldyn wheel** `smoldyn-2.76.dev0+vcell.e86d552-cp312-cp312-linux_x86_64` (1.2 MB) builds with
       `build_smoldyn.sh`'s flags (`OPTION_VCELL`, NSV, no OpenGL). It is built on conda-forge Python 3.12 in the pixi
       image: manylinux's Pythons have no `libpython`, which Smoldyn's CMake requires. The recipe also needs conda's
       prefixed `ar`/`ranlib`, an explicit `SMOLDYN_VERSION`, a writable source tree, and retagging (it writes
       `py3-none-any`).
     - **The solve:** registry_env@5's pins plus viva-pde-particle's engines locked in 72 s with no conflict. That is
       472 packages, about 4.4 GB installed: Python 3.12.13, numpy 2.5.4, fenics-dolfinx 0.10.0, PETSc 3.25.6,
       MPICH 5.0.1, vtk 9.7.1, netgen 6.2.2602, tellurium 2.2.13.1 (libroadrunner 2.11.0), python-copasi 4.48.311,
       pyvcell 0.5.2, libvcell 0.0.24, pyvcell-fvsolver 0.11.1.
     - **Imports:** all 22 key imports load together (Smoldyn, dolfinx, mpi4py, petsc4py, vtk, netgen, readdy,
       tellurium, COPASI, pyvcell, vcell-fenics, pbsim-common's COPASI and Tellurium steps, viva-pde-particle's
       `smoldyn_hybrid`). They need the `LD_LIBRARY_PATH` composed images already set, for libroadrunner.
     - **Runs, through compose-api's runner:** the pbsim-common COPASI compliance case completes. viva-pde-particle's
       example (four PDE + Smoldyn trials) gives values identical to its own runner's smoke.
     - The one gap: its documents name the emitter `local:ram-emitter`, a link only viva-pde-particle's own core
       registers.

     **Decisions (Jim, 2026-10-27):**
     - **D7c.1 Smoldyn is a wheel** built from `virtualcell/Smoldyn` at a commit and attached to a release there.
       The entry installs it by URL and sha256, not by a `build` step in our build Job.
     - **D7c.2 Documents name process-bigraph's emitters fully qualified:** `local:process_bigraph.emitter.RAMEmitter`,
       not `local:ram-emitter`. No short names are registered.
       *Revised 2026-10-29 (Jim):* the short names the engine itself registers for these three classes
       (`local:RAMEmitter`, process-bigraph's own default, `local:JSONEmitter`, `local:ConsoleEmitter`) are accepted
       too, checked as the qualified class (the entry's `short_names`); the document is not rewritten. Every other short
       name stays refused, since the engine's include `RunProcess`, `RestProcess` and `GitRemoteProcess`.
     - **D7c.3 The prebuilt image stays.** viva-pde-particle@1 still runs documents that use only its classes (the
       resolver prefers a declared environment that covers them). The composed entry is what lets its classes join a
       mash-up with other entries.

     **Parts (one PR each, merge commits):**
     - **7c-1. process-bigraph's emitters are admitted.** A manifest entry for the core's `process_bigraph.emitter`
       module (RAMEmitter, JSONEmitter, ConsoleEmitter):
       - level `tested`;
       - no install of its own: every composed environment installs the core (`composition.core`);
       - provided by every composed environment and mash-up, and by viva-pde-particle's image (its read-back lists
         process-bigraph 1.9.1).

       `members_of` and validation count it there. A document may then carry `local:process_bigraph.emitter.RAMEmitter`,
       which closes the parked "emitters in submitted documents" item. Tests cover a submission with it accepted, and
       `local:RAMEmitter` still refused.
       - *As built (2026-10-27):*
         - **The entry:** `kind: core` in `registry/manifest.py`. A core entry has module roots, no `install` and no
           `conda`. `process-bigraph-emitters` (version 1.9.1, the core's) covers `process_bigraph.emitter`, at
           `tested`, with `bundles: [viva-pde-particle]`.
         - **Validation** (`_core_reason`): a core class is admitted when the run's version is composed (its standing
           has members) or its environment is in the entry's bundles. It is refused otherwise, as in registry_env@1,
           built the old way on process-bigraph 1.0.5. Short names stay refused.
         - **Resolver and members:** `needed_entries` and `members_of` leave core entries out, so the core never
           decides where a run goes, names a mash-up, or appears among an environment's entries. Listing one in
           `entries` is a composition problem.
         - **Read-back:** a composed version reads back the core's roots too (`version_roots`), as does a prebuilt
           image that bundles it. The composite checker therefore knows the emitters once a version is read back
           again: re-read registry_env@5, the mash-up and viva-pde-particle@1 after the release.
     - **7c-2. `install.url`.** A manifest entry may install a wheel by `url` and `sha256`. The pixi generator writes
       `{ url = … }`, and the lock records the hash; a mismatch fails the lock.
       - *As built (2026-10-27):* the plan's last clause was wrong, and was corrected by testing pixi in its image.
         **pixi checks no hash for a direct URL**, neither when it locks nor when it installs: a wrong `#sha256=`
         fragment locked and installed `six` without complaint. So:
         - **`Install`** gains `url` (an https `.whl`, with no query or fragment, so nothing needs escaping) and a
           required `sha256`. The distribution's name comes from the wheel's file name.
         - **The generator** writes `{ url = "<url>#sha256=<sha256>" }`. The lock therefore carries the expected
           hash, and a different hash is a different lock and identity.
         - **The definition** checks each URL wheel in the lock before `pixi install`: it installs curl, fetches the
           wheel, runs `sha256sum -c`, and exits with "sha256 mismatch: <url>". Run in the pixi image, a good hash
           passes and a bad one fails. The lines appear only when the lock has a URL wheel, so every existing
           definition, and so every existing version's identity, is unchanged.
         - **The uv export** requires the wheel as `name @ <url>#sha256=<sha256>`, whose hash uv does check.
     - **7c-3. The Smoldyn wheel workflow** in `virtualcell/Smoldyn`, pushed with Jim's go-ahead. A workflow builds the
       wheel at a commit, as in the local test, and attaches it to a release (`vcell-pyhybrid-<commit>`).
     - **7c-4. The entries:**
       - `smoldyn-vcell` (library, the wheel), `vcell-fenics` (library, git at its commit) and `pyvcell-fvsolver`
         (library, PyPI);
       - viva-pde-particle given an `install` (git at its commit, the `reference` extra), its `conda:` engines and
         `requires:`;
       - a compliance case kept with it: a short PDE + Smoldyn ensemble with fixed seeds, the emitter fully
         qualified, and its expected values;
       - tested locally (lock, install, the case) before merge.
       - *As built (2026-10-27):*
         - **The wheel:** release `vcell-pyhybrid-e86d552` of `virtualcell/Smoldyn`, built by its workflow (#1, 7c-3).
           sha256 `bb033bcc…`, checked on download. Builds are not bit-reproducible, so the entry takes the release
           asset's hash.
         - **The entries:**
           - `smoldyn-vcell` (by URL), `vcell-fenics` (git `4dab281`), `pyvcell-fvsolver` 0.11.1 and `zarr` 3.4.1;
           - viva-pde-particle gains `install` (git `21dfe46`, viva-pde-particle#67's merge, below), the
             `reference` extra, its conda engines, and `requires`.
         - **`members_of` for a prebuilt image** now includes its bundled entries' requirements, which the image
           installs its own way. Without that, a document of viva-pde-particle's classes alone would no longer be
           covered by its image and would make a mash-up, breaking D7c.3.
         - **Compliance case `viva-pde-particle/fokker-planck-ensemble`:** its own example (four seeded PDE + Smoldyn
           trials) with the emitter fully qualified. A `scalar` expectation's `field` may now be a path
           (`values.2.0`).
         - **Checked with compose-api's own code, in Docker:**
           - a document of its ensemble, `CopasiUTCStep` and RAMEmitter needs ten entries; no declared environment
             covers them; they are composable, so `mash-05956395cf`;
           - its generated workspace locked in 45 s (462 packages);
           - the definition's URL check passed against the release;
           - `pixi install --frozen` succeeded;
           - compose-api's runner ran both cases, and its evaluator passed both: viva-pde-particle's nine
             expectations, and pbsim-common's COPASI case against its reference;
           - validation admits the case document in the mash-up.
         - **`EnsembleRunner` imported its config (decided 2026-10-27).** Its `trial: "module:function"` imported
           and called whatever a document named, which the address check never sees. Jim chose a fix in the class
           (vivarium-collective/viva-pde-particle#67, merged as `21dfe46`): each trial function has its own
           `Ensemble` subclass naming it in code (`FokkerPlanckEnsemble` for `trial_rho`), so the document picks the
           trial by its address, its config is only `params`, `seeds` and `workers`, and `EnsembleRunner` is gone.
           The same PR names the emitter fully qualified in `ensemble_document`. The case document moved to
           `local:viva_pde_particle.ensemble.FokkerPlanckEnsemble`, and its values are unchanged.
         - **The prebuilt image** (viva-pde-particle@1, `sha-8c16827`) still has `EnsembleRunner`, and a prebuilt
           run's classes are not looked up. After the release, `environments create viva-pde-particle --image
           …viva-pde-particle-compose@sha256:<sha-21dfe46's digest>` makes @2; it becomes the default, `environments
           inspect` reads it back. *(Done 2026-10-27: @2 is `sha256:519e396c…`, the default, and its read-back
           lists 16 classes and no `EnsembleRunner`. Jim chose to keep @1.)*
     - **7c-5. Live:** a release, then a document combining viva-pde-particle's processes with `CopasiUTCStep`,
       submitted signed in. It creates its mash-up, locks and builds it (expect a large image), and runs.
       - *As built (2026-10-27):*
         - **The document:** `FokkerPlanckEnsemble` (four seeded PDE + Smoldyn trials), `CopasiUTCStep` on
           `phase_cycle.sbml`, and two `local:process_bigraph.emitter.RAMEmitter`s.
         - **The first lock failed** on 0.7.63 with "Git executable not found": the lock Job runs in the pixi image,
           which has no git, and viva-pde-particle and vcell-fenics install from git. #452 (0.7.64) runs the locks
           with `pixi exec --spec git`. A run creates only a mash-up's first version, so `environments create
           mash-05956395cf` made @2, which locked and built in about five minutes.
         - **Run 8816** completed in `mash-05956395cf@2`. Compose-api's evaluator passed both halves: the four
           ensemble values matched viva-pde-particle's case exactly, and the COPASI time course its reference.
         - **Compliance** ran by itself once @2 was ready (runs 8817–8819): viva-pde-particle and pbsim-common
           `tested`; the libraries `untested`, having no classes.
         - **Re-reads:** registry_env@5 and `mash-0a364f43c1@1` now list the `process_bigraph.emitter` classes.
         - **Two gaps, fixed after:**
           - *An administrator could not set a mash-up's default or retire its versions.* `PUT …/default`,
             `…/retire` and the compliance rerun looked the name up in `environments.yaml` only, so a mash-up was a
             404. They now find it in the database, as the reading routes do. Until then runs still reached @2, as
             the newest version.
           - *The generic check refused `viva_pde_particle.steps.spatial_export.SpatialExport`:* its
             `exported: list[map]` accumulated. vivarium-collective/viva-pde-particle#69 declares
             `overwrite[list[map]]`. It reaches compose-api with the next bump of viva-pde-particle's commit.

8. **Retire** what composition replaced (surveyed 2026-10-26, when registry_env@5, composed, became the default).

   **What still uses the old paths:**
   - **The deployed definition.** `versions.version_for` adopts pbest's generated definition of `simulator_registry.json`
     as registry_env's version the first time it sees it (`adopt_deployed`), and `shared_image()` hashes the same
     definition for the environment pages. Since @5 is the default this only matters when no default exists: a fresh
     deployment, and the test fixtures.
   - **`PREBUILT_SIMULATORS`** (`api.env`) pins viva-pde-particle's image by digest. It is read by `simulator=` checks,
     the deployed definition of a prebuilt run, `/webapp/config` (the new-simulation page's list) and the environment
     summaries. A version already records the same image.
   - **The committed manifests** (`registry/manifests/*.json`, regenerated by `registry-manifests.yml`, open as #403)
     serve `GET …/manifest`, the headers, the environment pages, the SED-ML translator's compile step and
     `tests/registry/test_solvers.py`. Every composed version now reads its own interfaces back.
   - **The shared uv path** (`environments/lock.py`, `SharedSpec`, the uv lock Job): `create` for a shared environment
     from a library list, including `origin=custom` lists, and `POST …/versions/preview`. registry_env is composed,
     so nothing takes this path unless asked.
   - **pbest**, a git-pinned dependency, supplies three things: `ContainerizationFileRepr` and
     `ContainerizationEngine` (types; the first is stored with every simulator row), and
     `generate_container_def_file`, used only by the deployed definition above.

   **Decisions (Jim, 2026-10-26: D8.1–D8.6 confirmed):**
   - **D8.1 A version is always a database record.** A run that names no version takes its environment's default;
     with none (a fresh deployment), the run is refused (503, "an administrator creates its first version") instead
     of adopting a definition. A fresh deployment's first step is `environments create registry_env`. Test fixtures
     make a ready composed version.
   - **D8.2 Versions made the old way stay runnable by number.** registry_env@1 (pbest's image) and the runs and suite
     runs that name it keep working; nothing about them is rewritten.
   - **D8.3 A prebuilt image is a version.** `simulator=`/`environment=` for a prebuilt environment check its versions,
     not a setting; a new digest is registered with `environments create viva-pde-particle --image …` (already
     supported) and made the default. `/webapp/config` lists the prebuilt environments that have a ready default.
     `PREBUILT_SIMULATORS` is removed from `api.env` once 8b is live.
   - **D8.4 An environment's interface manifest is its default version's read-back.** `GET …/manifest` serves it in
     the same `pbg-interfaces/1` form (so the webapp's checker and the translator are unchanged), and the translator
     is given it as a file. The committed files, `registry-manifests.yml` and #403 go; the describe script's pin
     stays in `environments.yaml`, since the read-back uses it.
   - **D8.5 The shared uv path goes, with `preview` and custom library lists.** Creating a version of a composed
     environment takes a date; a list of libraries is refused, and `POST …/versions/preview` and the CLI's
     `environments preview` are removed (a breaking change to the API, which pbest does not use). The version diff
     planned in plan-webapp-admin step 3 (`?against=`) replaces the preview. `origin=custom` versions already made
     stay readable.
   - **D8.6 compose-api stops depending on pbest.** The two types are copied into compose-api, with the same fields,
     so stored simulator rows read unchanged; the git pin and `[tool.uv.sources]` entry go. pbest keeps calling
     compose-api over HTTP through `compose-api-client`, so its `operation_id`s stay as they are.

   *As built, 8a (2026-10-26):*
   - `versions.version_for` takes the shared environment's default from the database; with none it raises
     `NoDefaultVersionError`, which the app answers 503 with the command that makes one. Nothing adopts pbest's
     definition any more; a prebuilt environment still adopts its pinned image until 8b.
   - `shared_image()` leaves `registry/environments.py`: an environment is offered when it is the shared one or a pinned
     prebuilt (`offered`), and the shared one's summary names no image (`stale` only compares a prebuilt's).
     `builds.environment_definition`, unused, is gone. `shared_image()` lives on in `registry/generate.py`, the
     committed-manifest generator, which 8c retires; `simulator_registry.json` keeps two users until then (that
     generator and `environments/lock.py`, 8d), so it goes with the last of them.
   - The test database seeds registry_env with a ready default running pbest's definition, which the SLURM tests
     build and run (`tests/fixtures/postgres_fixtures.seed_shared_default`), and the `simulator` fixture reuses it.

   *As built, 8b (2026-10-26):*
   - A prebuilt environment is offered when it has a default version that is ready or building, and runs take that
     version's image (`versions.prebuilt_images`); with no default, `version_for` raises `NoDefaultVersionError` with
     `environments create <name> --image …`. Nothing adopts a pinned image any more; `prebuilt_image` and the
     `prebuilt_simulators` setting are gone.
   - Every place that read the setting takes the images from the database: `simulator=`/`environment=` checks (an
     unknown or unregistered name is still "unknown simulator", 400), inference, the environment summaries and
     catalog, the image-status routes, `/webapp/config`'s list, and the simulation listing (a run's simulator named
     by any version that had its image, `versions.prebuilt_names`; `?simulator=` by the default's image).
   - Only environments.yaml's prebuilt environments can have one: tests that used made-up names use
     viva-pde-particle, registered through `tests/fixtures/postgres_fixtures.register_prebuilt`.
   - Production already had what this needs: viva-pde-particle@1, ready and its default, records the digest
     `PREBUILT_SIMULATORS` pins. `PREBUILT_SIMULATORS` leaves `api.env` once this is live (the running release still
     reads it).

   *As built, 8c (2026-10-26):*
   - Before it: viva-pde-particle@1 had nothing read back, so `environments inspect viva-pde-particle 1` was run in
     production. It now lists the 14 classes its committed manifest did, and 139 packages (process-bigraph 1.9.1).
   - `environments/manifests.py` serves a version's read-back as its environment's manifest, annotated with each
     component's registry entry: `GET …/manifest` (ETag over the content), the headers, the environment summaries
     and the catalog. A mash-up's manifest is served too.
   - SED-ML archives are translated against the manifests of their solvers' environments' default versions, written
     to files for process-bigraph-lang. registry_env@5's read-back and the committed `registry_env.json` (read from
     @1's image) differ only in pbsim_common#21's `overwrite[...]` outputs on the comparison and statistics steps and
     `CopasiUTCProcess`; BIOMD 12 translated against each gave byte-identical output.
   - Gone: `registry/manifests/`, `registry/generate.py`, `registry-manifests.yml` (closing #403), the
     `PREBUILT_SIMULATORS` line in `api.env`, and `shared_image()`. `simulator_registry.json` remains for
     `environments/lock.py` (8d) and the test database's seed.
   - Tests: the test database's registry_env default carries registry_env@5's read-back
     (`tests/fixtures/resources/registry_env.interfaces.json`); @1's committed manifest is kept as a fixture for the
     compliance test that needs the image before pbsim_common#21; the webapp's tests keep copies of the two
     manifests under `webapp/test/fixtures/`.

   *As built, 8d (2026-10-26):*
   - Gone: `environments/lock.py` (`SharedSpec`, the uv lock of a library list), `environments/definition.py` (the
     shared definition made from it), `service.preview` and the shared branch of `service.create`,
     `POST …/versions/preview` (`preview-environment-version`) with the client's `preview_environment_version` and
     the CLI's `environments preview`, and the `LockPreview`/`PackageChange` models.
   - `NewEnvironmentVersion` loses `libraries` and refuses unknown fields, so a library list is a 422 rather than
     ignored. `service.create` now makes only a prebuilt version; a composed one is `create_composed`'s.
   - `simulator_registry.json` and its loader move to the tests (`tests/fixtures/`), for the test database's seed,
     which runs pbest's definition of it for the SLURM tests; 8e replaces that seed.
   - Kept: the uv export of a composed version (`uv_export.py`, the uv lock Job), and every version made the old way,
     readable, with its lock (registry_env@1 has none; `origin=custom` versions, if any, keep theirs).

   *As built, 8e (2026-10-26):*
   - `ContainerizationFileRepr` and `ContainerizationEngine` are copied from pbest 0.6.5 into
     `compose_api/simulation/containerization.py`, members and values unchanged: stored rows map the engine by name and
     the wire form stays `containerization_engine: 2`.
   - The test database's seed runs registry_env@1's definition, copied verbatim from production (simulator 286, md5
     `0f31dda063001f72dab1f6a0c6b284f2`), into `tests/fixtures/resources/registry_env_at1.def`. It is the text pbest
     generated from the library list in the tests, byte for byte, so the SLURM tests build and run what they did; the
     library list (`tests/fixtures/simulator_registry.py` and its JSON) goes.
   - Gone with pbest: its git pin and `[tool.uv.sources]` entry, the `compose-api-client` override its client pin
     needed, `spython` (and the Windows `pwd` stub for it in `tests/__init__.py`), git in the API image, and the unused
     `introspect_package` and `list_packages_from_dependencies`, which took pbest's dependency types. pbsim-common,
     tellurium, COPASI and the Jupyter stack leave the service's environment with it.
   - process-bigraph 1.9.1 and bigraph-schema 1.8.1 are dev dependencies: the runner's tests run on the engine
     composed images install. The test that read a wrapped `.pbg` back through pbest's CLI reads it with the runner.

   **Order:** 8a, 8b, 8c, 8d, 8e. Each is one PR, released and checked live before the next: a run with no version
   takes @5; viva-pde-particle runs by its version; the checker and SED-ML runs use read-back manifests; creating a
   version still works; the suite runs as before.

## Verification

- **Unit tests:**
  - generating pixi from entries;
  - the lock Job's shape and the parsing of its log;
  - the runner on a small composite;
  - evaluating compliance (pass, fail, tolerance);
  - the resolver choosing a covering version or creating a mash-up;
  - a lock conflict reported as a 409.
- **Live:**
  - A composed registry_env version builds. Its read-back lists `libvcell==0.0.24` and process-bigraph ≥1.9.1, and compliance records `tested`.
  - Ciliberto and the 300-model suite run on it.
  - A mash-up, for example viva-emitters with registry_env's entries, is built implicitly from a run.

## Open questions

- **Where the pixi image and the builder's pixi version are pinned.** Probably beside the describe pin in `environments.yaml`.
- ~~How a mash-up is named, and when an implicit mash-up is garbage-collected.~~ Proposed as D7.6 and D7.8.
- **Placement across islands when a composite cannot share one environment** (EV6–EV8, rule 3 of decision 5). It stays out of this round: a conflict is reported, not split.

## Environment-scoped pins

An environment may pin an entry to a commit of its own (`pins` in `environments.yaml`, for named shared environments only): see [plan-environment-scoped-pins.md](plan-environment-scoped-pins.md).
