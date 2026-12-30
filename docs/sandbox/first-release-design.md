# Sandbox first release: design

**Design · 20 December 2026 · updated 23 December 2026 · Novrus Shehaj, with Claude Code**

This document turns [background, goals and strategy](background-goals-and-strategy.md) into a design that an
implementation plan can be written from. The strategy's decisions are binding here. Where this design and the
strategy disagree, the strategy wins and this document is wrong.

Three kinds of statement appear below:

- **Strategy (2026-12-18):** decided by Jim Schaff and Novrus Shehaj, recorded in the strategy.
- **Decided (2026-12-20):** decided by Novrus in the design conversation that produced this document.
- **Proposed:** a call made while writing this design. Each is a default the implementation plan may follow, and any
  reviewer may overturn it.

The earlier plans in `.agents/` (`SANDBOX_EXECUTION_PLAN.md`, its gVisor predecessor and
`FIRECRACKER_INTEGRATION_PLAN.md`) are reference material only. Their admin-only `sandbox_role`, their treatment of
builder versions as a permanent exception, their admin-flagged untrusted entries as the starting point and their
non-scheduler host service are all superseded by the strategy and by the decisions below.

## 1. Intent

A researcher should be able to put a few lines of their own Python between two registered process-bigraph components
and run the workflow, without first getting that code reviewed into the registry. Compose runs it in a Firecracker
microVM, because trust belongs to code and not to people (strategy). The researcher submits the way they do today,
gets the same status and results experience, and can repeat yesterday's run after editing the adapter today.

The first release is deliberately narrow: **run-local adapters on top of an approved environment**. It needs no
sandbox builds, no private catalog and no third-party packages. It establishes the execution boundary that every later
capability (registered private components, sandbox builds, sharing through groups) will reuse.

## 2. Decisions this design rests on

### From the strategy (2026-12-18), restated briefly

1. Trust belongs to code. One unvetted component isolates the whole run. Isolation follows from the code, never from
   a role the caller holds. There is no user-facing sandbox role.
2. Five permissions, each checked by the service: look, run trusted, submit untrusted code, build trusted, administer.
3. Compose controls the process-bigraph runner. User code participates only as a process, step, emitter or composite.
   No scripts, modules, shells or commands are ever offered as entry points.
4. Private only, for now. Public visibility is refused at submission and later. Sharing is not designed in.
5. If isolation is unavailable, refuse before accepting work. Never fall back to SLURM's ordinary route or to a
   privileged builder.
6. Firecracker is the isolation technology. Sandbox jobs likely get their own SLURM partition or QOS; capacity is the
   SLURM queue for now.
7. Defense in depth at three layers: the sandbox, the host, and the Linux account the work runs as. Untrusted work may
   get its own, less privileged account. The run contract is published for users and is configurable.
8. Application developers own the switch that stops sandbox admissions. UCHHPC administrators patch the hosts;
   application developers patch Firecracker, the guest and the launch tooling.
9. Guest files, logs and events are untrusted. Compose validates returned data, builds the downloadable archive and
   decides the final state. Success is shown only when authorized users can retrieve the accepted results.
10. Revocation is parked, except: a run records its owner and exact environment version and lock; access is checked
    again when queued work starts and when results are retrieved; a version can be put in a state that blocks its use.
11. Builder versions keep their current route until the sandbox exists. After that they become a database-tracked
    group (sharing, never trust), and their members' code runs only in the sandbox.

### Decided in the design conversation (2026-12-20)

| Question | Decision |
|---|---|
| Where does a sandbox run start? | **A SLURM job on a dedicated sandbox partition**, submitted under a separate, less-privileged Linux account. On a KVM node the job calls a root-owned launch helper that boots a fresh microVM, streams inputs in and streams one output archive back. |
| Is the sandbox a tier behind the same API or a second service (G7)? | **The same service and the same backend (SLURM).** The sandbox is a partition, not a second execution backend. This answers the strategy's open G7 row. |
| How does a researcher's adapter get into a run? | **First release: the adapter travels with the run.** Explicit registration as a private catalog entry comes later, together with sandbox builds. Automatic registration is not planned. |
| How do researchers specify components? | Registered components by their `local:<module>.<Class>` address as today, plus run-local adapters in the archive, on an approved environment version. |
| How does automatic routing appear in clients? | **Automatic, announced after submission.** No preview or confirmation step in the first release. |
| How is the work sequenced? | **Two tracks that meet at the trial.** A Compose track built switched-off and tested in CI against a fake launch helper, and a host track that starts when UCHHPC says yes. The launch helper contract is written first and binds both. |
| How does a `local:glue.…` address resolve? (2026-12-21) | **Compose's runner registers the glue classes** with process-bigraph's `core.register_link`. A plain `local:` address is looked up only among registered links, so `glue/` on the import path alone is not enough (verified with process-bigraph 1.11.2, bigraph-schema 1.8.4). The runner is built into every image, so this is a new runtime contract: only environment versions built after the change can run glue. |
| How does an unprivileged SLURM job launch a microVM? (2026-12-21) | **A narrow `sudo` rule to one fixed, root-owned helper**, the form the sandbox repository already uses for `fc-jail`. Root only installs approved disks and boots, stops and cleans up jails; the unprivileged job streams files over vsock, so root never reads guest bytes. A VM never outlives its SLURM job and stays within the job's allocation (§7). The store is root-squashed. |
| Where is a sandbox run's output checked before publishing? (2026-12-21) | **In a Kubernetes Job with no secrets and no service-account token**, built with the existing build Job machinery (`build_k8s.py`; production runs `BUILD_BACKEND=k8s`), as the private-artifact conversion Job already handles an untrusted archive. Not in the API pod, whose user can read the SLURM and GitHub App keys. |

### Decided while writing the contract (2026-12-22)

By Novrus, for Jim's review. The rules are in the [contract](launch-helper-contract.md).

| Question | Decision |
|---|---|
| What is copied out when a run hits its time limit or is cancelled? | **Only `guest.log`.** The output would not be published anyway (§6.9). |
| What does a researcher get when their workflow ends with an error? | **Its files and its log**, with the run marked `FAILED`. |
| Whose versions are checked? | **The run command's and the root helper's.** A new VM profile does not need a new contract version. |
| Are hidden files accepted? | **Inside folders of `output/`, not directly under it.** Zarr results need them. |
| Which part of a long log is kept? | **Its start and its end**, 10 MiB at most. |
| How big is a VM? | **1 CPU and 2 GiB for the trial.** A larger profile comes before the pilot. |
| Who checks that the job is big enough for its VM? | **The root helper**, from the job's cgroup. It refuses if the limits are missing. |
| What happens after a failed cleanup? | **The helper boots no more VMs on that node** until the leftover is gone. |

## 3. Goals, non-goals, anti-goals

**Goals for the first release**

- A signed-in researcher holding "submit untrusted code" can submit a workflow with run-local adapter modules and get
  results through the existing API, CLI and web app.
- Compose decides the route from the code in the submission and tells the researcher which route was taken and why.
- An administrator can run a trusted workflow in the sandbox on request (the trial).
- Every refusal happens before anything is staged or recorded, with a clear reason.
- Rerunning yesterday's run reproduces it: same input bytes, same adapter bytes, same environment version.
- An application developer can stop sandbox admissions at once without stopping trusted simulations.
- The ordinary trusted path behaves exactly as before.

**Non-goals (first release)**

- Private catalog entries, explicit registration, private environments per researcher.
- Building environments in the sandbox; installing anything from PyPI, conda-forge, GitHub or uploads.
- Adapters that need packages the approved environment lacks.
- Sharing with anyone; groups; migrating builder versions.
- Live engine events during a sandbox run.
- Fair scheduling inside the sandbox partition beyond a per-researcher concurrency cap (§6.5).

**Limits per researcher (strategy: "Limit concurrent builds, compute time and retained storage per user").** In the
first release: concurrency through the sandbox requester cap (§6.5); compute time through the per-run time ceiling
(§6.9) times that cap; retained storage through a per-researcher cap on the bytes of their sandbox runs' published
datasets, which Compose already measures at publication (Proposed setting `sandbox_storage_cap_bytes`), checked at
submission. Daily compute budgets come later with fair scheduling.

**Anti-goals: failures even if everything "works"**

- Any path in this release on which code from a `glue/` module, or any run classified as needing the sandbox, reaches
  SLURM's ordinary partition, the privileged builder or the privileged read-back, including on retry, resume or a
  disabled sandbox. After a rollback to code from before this work, the backstop is that glue code cannot execute
  outside the sandbox (§6.5).
- A sandbox run reported `COMPLETED` before Compose has validated and published its results.
- Anything a guest wrote being trusted: its files, its logs, its exit claims, its events.
- A sandbox run reading another user's data, service credentials or the ordinary storage tree.
- A change in behavior for anonymous or trusted submissions, including pbest's.

## 4. Constraints

- **Deploys are GitOps; every deployed state is a release.** A settings change ships as a release PR. That makes a
  settings flag too slow to be the emergency stop (see §6.4).
- **Settings are cached at import** (`get_settings()` is `lru_cache`d); a changed setting needs a restart.
- **New columns and enum members need idempotent alembic revisions** (`ADD COLUMN IF NOT EXISTS`).
- **Every API operation needs a CLI command** (`tests/client/test_cli.py`), and the generated clients and
  `webapp/app/api/schema.d.ts` must be regenerated with `make clients`.
- **Remote paths come only from `compose_api/simulation/hpc_utils.py`.** New sandbox paths get helpers there.
- **Tests never branch on `slurm_backend.kind`.** Backend differences are fields on `SlurmBackend`.
- **The UCHHPC/sandbox repository** (checked out at `~/Github/UCHC/sandbox`, branch `platform-dirs` at `73e79f0`) is
  the host track's starting point. Read on 2026-12-21: `Bare-Metal-Ubuntu-Linux/firecracker/jail/fc-jail` is a
  root-owned helper the runner account `fcrun` may run with `sudo`, which boots jailed microVMs with no network device,
  read-only drives, a vsock agent and a lifetime limit, and attaches environment drives only from root-owned
  `/srv/fc/images` checked against `artifacts.lock`. `omex/run-omex.sh` runs one archive with a copy of compose-api's
  runner and copies output to `/srv/fc/results`. The tree exists in three copies (root, `MacOS/`,
  `Bare-Metal-Ubuntu-Linux/`). This design constrains that repository only through the contract in §7.
- **The sandbox repository stays separate from compose-api** (Proposed): it deploys root-owned binaries, a kernel and
  images onto HPC nodes through its own lock, not through Flux; it is the unit the pilot's security review examines;
  and after these decisions it shares only the §7 contract with compose-api.
- **Host-dependent work waits for UCHHPC's confirmation** (strategy, "Evidence needed before a pilot").

## 5. Approaches considered

**Where a sandbox run starts.** (A) a SLURM job on a dedicated partition under a second account, calling a root-owned
launch helper; (B) a separate Firecracker service on hosts outside SLURM, called over mutual TLS. **A was chosen:** it
matches the strategy's "capacity is the SLURM queue for now", uses the Linux-account layer of defense in depth, and
reuses the durable submission worker, job monitor and `scancel`. Its cost is that the KVM nodes mount the shared store,
so the VM boundary and the account's permissions are what keep a breakout from other people's data. B would have put
an escape on a host with nothing of value, at the price of building and operating a host service with its own journal
and capacity accounting.

**How the adapter gets into a run.** (1) explicit private registration; (2) automatic registration on submission;
(3) the adapter travels with the run. **3 first, 1 later, 2 not planned:** 3 needs no build and matches the strategy's
proposed first release; 1 arrives with sandbox builds when an adapter needs dependencies or a reusable name; 2 leaves a
version behind for every one-line edit.

**How routing appears.** (1) automatic, announced after submission; (2) explicit opt-in required; (3) automatic with a
preview endpoint. **1 was chosen:** it keeps the strategy's provisional "Compose selects isolation automatically",
adds no step for pilot researchers who know they are using the sandbox, and leaves older clients working. 3 can come
later if the sandbox's limits or waits differ enough to need warning before submission.

**Sequencing.** (1) Compose first, then connect; (2) trial first; (3) two tracks meeting at the trial. **3 was
chosen:** it keeps Compose's work moving while UCHHPC decides, and the contract written first keeps the fake and the
real helper aligned.

## 6. Design: Compose track

### 6.1 One run, end to end

A pilot researcher submits `experiment.omex` containing `document.pbg`, `glue/units.py` and a data file, naming
`registry_env@7`. The document wires a registered COPASI process to a registered emitter through
`local:glue.units.ConcentrationToCount`.

1. `POST /simulation/run` authenticates the caller and classifies the submission (§6.2). The `glue.` address and the
   presence of `glue/units.py` make the route **sandbox**, reason "`glue.units` is your own code". The caller is signed
   in and holds "submit untrusted code"; admissions are open; `registry_env@7` is ready, was built with runner
   contract 3 (glue support), and has a prepared VM disk; no public visibility was requested. Nothing has been staged
   yet.
2. The handler stages the files and inserts the simulation and its submission with `route=sandbox`, the sandbox queue,
   ownership (private), labels `environment_version=registry_env@7` and `execution=sandbox`, and the glue digests.
   The response carries `execution=sandbox` and the reason.
3. The submission worker claims the row, rechecks admission and the version, and dispatches through the sandbox
   simulation service: the second SSH identity uploads the inputs into the sandbox run directory and `sbatch`es the
   sandbox job script to the sandbox partition. The run's `HpcRun` has `backend="sandbox"` and its SLURM job id.
4. The job, running as the sandbox account on a KVM node, calls the host track's unprivileged run command with the
   run directory and the VM disk's digest. Through its one `sudo` rule, the run command has the root helper boot a
   fresh microVM with no network device, inside the job's allocation. The run command then streams the inputs in over
   vsock. Inside the VM, the image's own runner (contract 3) unpacks the archive, registers
   `glue.units.ConcentrationToCount` as a link, and runs the composite. Within the time limit the run command streams
   `output.tar` back, the helper destroys the VM, and the run command writes `result.json`.
5. The sandbox poller sees the job end. It does not report `COMPLETED`. The run enters collection.
6. The worker starts a collection Job in Kubernetes with no secrets. It reads `output.tar` under strict limits,
   validates every member, writes accepted files into the run's ordinary experiment directory and builds
   `results.zip`. The worker then rehashes what was published, registers datasets, records Compose's own job events,
   and only then sets the final status.
7. The researcher downloads results through the existing routes, which find them where they always look.

Tomorrow the researcher edits one line of `glue/units.py` and submits again: a new run, new digests, same environment.
To repeat yesterday's run, they resubmit yesterday's stored input with `registry_env@7` (§6.11).

### 6.2 Admission and routing

Routing is decided in the submit handler, before staging, by one function that returns a typed decision:
`trusted`, `sandbox(reason)` or `refused(status, reason)`. The same function is called again by the worker before
dispatch. The decision is a value, never inferred from text.

A submission needs the sandbox if any of these hold:

- any document in it (nested archives included) names a `local:glue.<module>.<Class>` address;
- the archive contains anything under `glue/`, even unused (Proposed: an archive carrying code never runs on the
  ordinary route, whether or not a document names it);
- the caller passed `execution=sandbox`.

The rest of today's validation is unchanged: registered addresses must still pass `registry/validation.py`'s checks
against the chosen version's standing; `local:!` and other protocols are refused on every route; unsafe HDF5 is
refused on every route.

**Upload size.** Compose's existing limits (release 0.7.141) apply to sandbox runs too. An archive can be at most 64 MiB,
both as uploaded and unpacked, and an archive inside it counts twice: once for itself and once for its files. Its
composite documents can total at most 16 MiB. The researcher's data files travel in the same archive, so they count as
well. Reading the upload comes first, so one that is too large is refused with 400 before any check in the table below.

Refusals, in the order they are checked (Proposed status codes, following the earlier plans where they agree):

| Condition | Response |
|---|---|
| Needs the sandbox and the caller is anonymous | 401 |
| Caller lacks "submit untrusted code" | 403 |
| `execution=hpc` together with glue code | 400, "this run contains your own code and runs only in the sandbox" |
| Sandbox not configured, or admissions stopped (§6.4) | 409, "the sandbox is not accepting runs" |
| `visibility=public` requested | 400 |
| The caller's retained sandbox results exceed their storage cap | 429, naming the cap and their usage |
| A prebuilt simulator (`?simulator=`) requested with glue | 400 (Proposed: first release supports environment versions only) |
| No environment version resolvable without a new build, or the resolved version has no prepared VM disk | 409, naming the version |
| The run has glue code and the resolved version's runner predates glue support (runtime contract below 3) | 409, naming the version and the first version that supports glue |
| A `glue.` address whose module is not in the archive, or a malformed glue member (§6.3) | 400 listing each problem |
| The version is failed, retired or otherwise blocked | 400, as today |

For a sandbox run the environment is resolved as today (explicit name and number, the environment's default, or
inference from the registered classes the documents name, ignoring `glue.` addresses), with one restriction: if the
result would need a new build or mash-up, the request is refused. The first release only runs on versions an
administrator has prepared for the sandbox (§6.10).

`execution=sandbox` on a workflow with no glue code routes a trusted run to the sandbox; it is refused under the same
conditions. That is how the administrator trial (§8) is submitted.

### 6.3 Glue code rules

- Glue modules live in a top-level `glue/` folder of the submitted archive as single `.py` files. No sub-packages, no
  compiled extensions, no other file types under `glue/` (Proposed).
- Module names match `[a-z_][a-z0-9_]*`; the address is `local:glue.<module>.<Class>`.
- Proposed limits: at most 32 modules, 256 KiB each, 1 MiB in total. They count towards the 64 MiB upload limit (§6.2).
- The API never imports, executes or parses glue code beyond reading its bytes and hashing them; only the runner
  inside the VM imports it. The API does not check that the class exists; a missing class fails inside the VM.
- Each glue file's SHA-256 is recorded on the run (Proposed: in the submission request record and as an
  `input`-kind dataset attribute), with the archive's own digest.
- **The runner resolves glue addresses** (`compose_api/environments/runner.py`). It already unpacks the archive into
  its working directory (`load_document`). With glue enabled, it puts that directory on Python's import path, imports
  each `glue.<module>` that a `local:glue.<module>.<Class>` address names, and registers the class with
  `core.register_link("glue.<module>.<Class>", cls)` on the core from `build_core()`, before building the composite.
  `local:!` stays refused everywhere.
- **Glue is enabled only by an explicit switch the sandbox sets** (Proposed: `COMPOSE_RUNNER_GLUE=1`, passed by the
  helper in the guest and never by the ordinary job script). Without it the runner registers nothing, so a glue address
  fails with process-bigraph's "no link found" even if a glue archive somehow reached the ordinary route.
- **This is runtime contract 3** (`environments/pixi.py::RUNTIME_CONTRACT`). The runner is built into each image at
  `/opt/compose-api/runner.py`, so only environment versions built after the change support glue. Contract 3 must
  answer everything contract 2 did; code that checks `runtime_contract == RUNTIME_CONTRACT` today (admission,
  compliance, contents, service) must accept both. The pilot needs a new `registry_env` version built with it. The
  trial has no glue and can use any version.

### 6.4 Permission and switches

- **"Submit untrusted code"** is granted through an Auth0 role named by a new setting (Proposed:
  `untrusted_code_role`, empty = nobody holds it, `DEFAULT_ROLE` refused), following `environment_builder_role` and
  `suite_curator_role`. It appears in `GET /auth/me` as the capability `simulations:submit-untrusted` through
  `authorization.CAPABILITIES`. It decides whether a caller may submit code that needs the sandbox. It never decides
  whether a run is isolated.
- **Configured.** A sandbox route exists only when its settings are complete: the second SSH identity, the partition
  and QOS, the store subtree and the helper's path on the nodes (§6.5). Incomplete settings mean "not configured",
  and the service starts normally with the sandbox refusing. A setting `sandbox_mode` with values `off` (default),
  `fake` (test and dev namespaces only; refused with `namespace=prod`) and `slurm` (Proposed) selects the route.
- **Admission switch.** Because a settings change is a release (§4), the emergency stop is a database flag, read on
  every submission and every dispatch, set by application developers through an endpoint and CLI command limited to
  the "administer" permission (below). Stopping admissions refuses new sandbox submissions with 409 and holds queued
  sandbox submissions without dispatching them. Runs already on SLURM continue and are collected; cancelling them is
  a separate action. Trusted simulations are untouched. The switch and VM disk preparation (§6.10) belong to the
  strategy's "administer" permission, which today is `environment_admin_role` (the tenant's `admin` in production).
  Not `admin_role`: production leaves it unset on purpose because it reads every private simulation, and operators
  must be able to stop work without gaining access to private research data (strategy).

### 6.5 Dispatch: the second account

- **Identity.** New settings for a second SSH identity (Proposed: `sandbox_submit_user`, `sandbox_submit_key_path`,
  `sandbox_submit_known_hosts`, same host and port as `slurm_submit_*`), plus `sandbox_slurm_partition`,
  `sandbox_slurm_qos` and the run command's path on the nodes. `SimulationServiceHpc` already takes its SSH provider
  as a constructor argument; the sandbox simulation service is an instance (or thin subclass) bound to the sandbox
  identity, so `find_simulation_job`, `submit_simulation_job` and `cancel_simulation_job` all act as the sandbox
  account.
- **Route on the submission.** `ORMSubmission` gets a `route` column (`slurm` default, `sandbox`), added by an
  idempotent revision. The worker selects the simulation service by route and never by anything else. A row with a
  route the worker does not know is left alone and reported, never dispatched.
- **Rollback safety, without separate queue states (decided 2026-12-21).** Code from before this work claims rows by
  state, lease and due time only (`hpc_db.claim_submissions`). After a rollback past the release that adds `route`, an
  old pod could therefore `sbatch` a queued sandbox row on the ordinary partition. That is accepted, because the glue
  code still cannot execute there. The runner unpacks the archive into a temporary directory that is never on Python's
  import path. It registers glue only when `COMPOSE_RUNNER_GLUE=1` is set, and the ordinary job script never sets it
  (§6.3). A contract-2 runner knows nothing of glue. Such a run fails with "no link found". A trusted run submitted with
  `execution=sandbox` would simply run on HPC, which its code is allowed to do. Separate sandbox queue states were
  considered and judged not worth their cost. Operational rule: before rolling back past the release that adds
  `route`, stop sandbox admissions (§6.4) and withdraw queued sandbox submissions.
- **No image work on the sandbox route.** The worker skips `ensure_image`. Instead it checks that the version's VM disk
  is recorded and present (§6.10); if not, the run fails with that reason. It never pulls, builds or joins a build for
  a sandbox submission.
- **Queue and fairness.** Sandbox submissions go in their own queue (Proposed: `sandbox`). Today the per-requester cap
  applies only to the `interactive` queue, and every other queue takes a share of `submission_max_active_jobs`, which
  would let sandbox runs take trusted runs' slots. So the sandbox queue gets its own limits in `SubmissionPolicy`
  (Proposed: `sandbox_max_active` and `sandbox_requester_cap`), counted apart from `submission_max_active_jobs`, with
  the per-requester cap applied there too. SLURM sees one account for all researchers, so this cap is what gives each
  researcher a fair share.
- **Inputs.** The sandbox account cannot read the service's staging tree. The worker uploads the staged files into the
  sandbox run directory over the sandbox identity (the existing upload path used when files are not staged on the
  store).
- **Job script.** A separate pure function beside `simulation_job_script`, tested the same way. It requests the
  sandbox partition and QOS and the CPUs and memory the VM profile sets for the job, with `--no-requeue`, then runs the
  run command.
  It does not run Singularity, write `events/`, announce artifacts or build `results.zip`. Those move to Compose
  (§6.8), because anything the sandbox account can write is treated as untrusted.
- **Run record.** `complete_submission` stores `backend="sandbox"`, `external_id` = the SLURM job id, and
  `slurmjobid` as usual. The ordinary SLURM polling path skips non-`slurm` backends already.

### 6.6 Storage layout

Proposed, to be confirmed with UCHHPC:

- **The ordinary tree is world-readable today** (staging writes 0644/0755; the job script runs `chmod -R a+rX` on
  outputs so the API can serve them). Keeping the sandbox account out therefore needs a directory permission at the
  top of the ordinary tree that denies it traversal, for example the namespace directory (`<base>/<namespace>`) owned
  by the service group with mode 0750 and the sandbox account outside that group. This goes on the list for UCHHPC.
- **The sandbox tree is therefore a sibling of the namespace directory, not inside it** (helpers in `hpc_utils.py`;
  Proposed: `<base>/sandbox/<namespace>/`), so closing the namespace directory does not also close the sandbox tree.
  Under it:
  - `runs/<experiment_id>/`, one per run, owned by the sandbox account and readable and deletable by the service
    group (the collection Job runs as the service user).
  - `disks/<sha256>.ext4` and the approved-disks list (§6.10), written only by the service account.
- **The store is root-squashed** (UCHHPC, 2026-12-21): root on a node acts as `nobody` on the store. The root-owned
  helper therefore cannot write anywhere on the store, which helps, and it can read only world-readable files there.
  VM disks and the approved-disks list are world-readable for that reason. That is acceptable because a disk is a
  repacked trusted environment, the list holds only digests, and private-repository versions are not prepared in the
  first release (§6.10). The sandbox account needs no access to `images/`, which also holds private-repository
  versions' images stored by hash.
- **Published results** go into the run's **ordinary** experiment directory (`sims/experiment-<id>/`), created and
  written by Compose after validation; no SLURM job ever writes there for a sandbox run. The results, datasets and
  compliance routes then work unchanged, because they already look there.
- The raw sandbox run directory is deleted after publication. Proposed: kept for 7 days after a failed or rejected
  collection, for diagnosis by operators, then deleted.

### 6.7 The launch helper contract

See §7. Compose's side: the job script passes only values Compose generated to the host track's unprivileged run
command; Compose reads only `result.json`, `output.tar` and `guest.log` back, and treats all three as untrusted.

### 6.8 Status, collection and publication

- **Sandbox poller.** Registered with `JobMonitor.register_backend("sandbox", …)`. It polls through the sandbox
  identity (Proposed: because `sacct` may not show another account's jobs). While the job is pending or running it
  reports SLURM's state. When the job ends, whatever SLURM says, the poller reports the run as still `RUNNING` and
  marks it due for collection. The public status values do not change.
- **Collection is leased and resumable.** It is a step of the submission worker, reusing its lease machinery, in a new
  submission state `collecting` (`SubmissionState`; the `state` column is a string, so no enum migration). Older code
  never claims it, because it is outside `ACTIVE_SUBMISSION_STATES`. If the API restarts mid-collection, another
  worker resumes it; every step is idempotent.
- **The collection Job (decided 2026-12-21).** The worker starts one Kubernetes Job per run, built with the existing
  machinery in `build_k8s.py` and polled the way build Jobs are (`K8sPoller`). It copies the structure of
  `build_k8s.artifact_job`, which already turns an untrusted archive into published files this way: no
  service-account token, no secret volumes, the no-network pod label the production NetworkPolicy selects
  (`ARTIFACT_NETWORK_LABEL` or a sibling), every capability dropped, a read-only root filesystem, unprivileged as the
  store's service user (the `BUILD_K8S_RUN_AS_*` settings), and a size-limited scratch `emptyDir`. Its steps:
  1. `fence` (init): fail the Job if the pod can reach the cluster's API server or the internet, before any untrusted
     byte is opened.
  2. `stage` (init): the store read-only; copies `output.tar`, `guest.log` and `result.json` to scratch, unopened.
     The sandbox account controls `runs/<id>/`, and this step reads as the service user, who can read the whole store.
     A symlink planted there could therefore make it copy another user's files into this run. So it opens each file
     without following links (`O_NOFOLLOW`, after checking the run directory itself is a real directory, not a link),
     accepts only regular files owned by the sandbox account and within size bounds, and fails the run on anything
     else. A file may be missing only if SLURM did not complete the job, or, for `output.tar`, if `result.json` says the
     workflow never finished.
  3. `validate` (init): offline, scratch alone, **no store mount**. This is the only step that parses guest bytes (rules
     below). It writes the accepted files, `results.zip` and a manifest (paths, sizes, SHA-256) to scratch.
  4. `copy` (container): the only step that writes the store. It copies the accepted tree into the run's ordinary
     experiment directory through partial files and renames, refusing any path outside the accepted-path rules, and
     then deletes the raw sandbox run directory without following links (a symlinked `runs/<id>` is removed as a link,
     never traversed). It reads no file's contents.
  The sandbox route is "configured" (§6.4) only when the Kubernetes build backend is.
- **Validation rules (the `validate` step).** Read `output.tar` member by member without extracting it. Accept only
  regular files and directories with canonical relative paths under `output/`. Reject links, devices, FIFOs, sparse
  files, absolute paths, `..`, hidden names directly under `output/`, duplicates (including case collisions), oversize
  members and any trailing data. Any violation rejects the whole archive. The limits follow the Dec 17 plan (512 MiB for
  the archive and for its unpacked total, 128 MiB per file, 10,000 members). On rejection the Job writes nothing into the experiment directory and leaves the raw
  directory for diagnosis (§6.6).
- **Publication, in the worker.** The Job's manifest is a claim, because the Job parsed untrusted bytes. The worker
  checks that every published path matches the manifest and the accepted-path rules, recomputes each file's size and
  SHA-256 (reading files is not parsing them), registers one dataset per file with the values it computed, registers
  the input and `guest.log` (as a `log` dataset, labelled as produced by the guest), and writes Compose's own
  `job.start` / `job.end` / `artifact.written` events through `api_events.py`. Then, in one transaction, it sets the
  final status. Any mismatch fails the run.
- **Final status.** `COMPLETED` only if SLURM reports the job completed, `result.json` reports a normal stop with exit
  0, the archive validated, and publication succeeded. `result.json` is written by the sandbox account (§7), so it can
  never override SLURM. Otherwise: `TIMEOUT` if SLURM or the helper reports the time limit,
  `CANCELLED` if cancelled, `OUT_OF_MEMORY` if SLURM, the helper or the guest reports it, and `FAILED` with a reason for
  everything else (including a rejected archive). When the run command failed, its exit code gives the reason. A guest's exit claim never turns a failure into success.
- **Ingestion.** The file-tailing `EventIngester` skips sandbox runs. The first release ingests no guest engine events
  (Proposed); the run page shows Compose's dispatch, SLURM and collection events.
- **"Collecting results"** is visible as a stage on the run's detail (Proposed: the same way submission state is shown
  behind `submitting` today), without a new public `JobStatus` value.

### 6.9 Cancellation and time limits

- Cancel routes by backend before the existing "no SLURM id" check in `handlers.cancel_simulation`: a sandbox run is
  cancelled with `scancel` through the sandbox identity. A queued sandbox submission is withdrawn as today.
- The time limit follows the existing `time_limit_minutes` policy, capped by a sandbox ceiling setting. It is the
  workflow's own time: SLURM's limit adds 8 minutes for setup, collection and a margin. The run command enforces it and
  destroys the VM well before SLURM's own limit (§7).
- Output from a cancelled or timed-out run is neither copied out of the VM nor published (decided 2026-12-22). Only
  `guest.log` is. Partial checkpoints come later.
- A workflow that ends with an error is different: its files are validated and published with its log, and the run is
  `FAILED`.

### 6.10 Environment VM disks

- A VM disk is prepared from an existing **ready, trusted environment version's SIF**: the SIF's filesystem repacked
  as a read-only ext4 image (`unsquashfs` then `mkfs.ext4 -d`, which runs no code from the image and needs no root;
  tested in containers on 2026-12-22). Using the SIF's own bytes means the sandbox runs exactly what HPC would.
- Preparation is an explicit administrator action (Proposed: an endpoint and CLI command), run on the trusted build
  path (a Kubernetes build Job, as other image work runs in production), never on the sandbox route. The disk is
  written world-readable to `<base>/sandbox/<namespace>/disks/<sha256>.ext4` (§6.6), and its SHA-256 and size are
  recorded on the version's image record.
- **Disks reach the VM through the helper's lock model.** The sandbox repository's `fc-jail` attaches environment
  drives only from root-owned `/srv/fc/images`, checked against its lock. That is stricter than booting from the shared
  store, so the design keeps it: Compose also writes each prepared digest to an approved-disks list that only the
  service account can write (Proposed: `disks/approved.json`). Before a boot, the helper copies a disk from the store
  into its root-owned local image directory only if its digest is on that list and the copied bytes match. Because the
  store is root-squashed, it reads both files as `nobody`. It reuses an installed copy after rechecking it. The job
  passes only the digest.
- Only prepared versions accept sandbox runs (§6.2), and only contract-3 versions accept glue. Builder versions,
  prebuilt simulators and private-repository versions are not prepared in the first release.
- The disk is the workflow's root directory inside the guest (decided 2026-12-22), because the image's software expects
  fixed paths such as `/opt/environment`. How the guest arranges that is the host track's decision. The disk is never
  writable, so it is made with an empty `/experiment` folder.

### 6.11 What users see

- **API.** `run-simulation` takes an optional `execution` (`hpc` | `sandbox`). The response's `metadata` carries
  `execution` and `execution_reason`. A new label key `execution` (in `LABEL_KEYS`) makes sandbox runs findable with
  `GET /simulations?label=execution:sandbox`. pbest and other existing callers are unaffected unless they send glue
  code, in which case they get a clear refusal or a sandbox run.
- **CLI.** `compose-api run` prints the route and reason after submitting and accepts `--sandbox`. New commands for the
  admission switch and disk preparation (admin only).
- **Web app.** The run page shows a sandbox badge, the reason, and the "collecting results" stage. Submission pages
  show the route after submitting. The sandbox controls appear only when `/auth/me` lists
  `simulations:submit-untrusted`; the server checks regardless.
- **Rerun.** Rerunning a sandbox run submits its stored input with its recorded environment version, never the
  current default. Any existing rerun or edit-copy path must carry the version explicitly for sandbox runs.
- **Published contract.** A short user-facing page describes what a sandbox run gets: no network, its own scratch,
  the resource profile, time limit, output limits, private results, no live events. It is published with the pilot.

### 6.12 Audit and observability

- Compose records, for every sandbox run, independently of the guest: who submitted, the route and reason, the
  decision's inputs (glue digests, archive digest, environment version, VM disk digest), the SLURM job id and node,
  start and end times, the helper's reported outcome, the validation outcome, and who retrieved results (Proposed:
  structured log lines and API events; a dedicated audit table later if security review asks for one).
- The helper writes its own host-side record (§7). No private payloads or credentials in either record.

### 6.13 Revocation properties kept from the start

- A run records its owner, its exact environment version (and through it the lock), the VM disk digest and the glue
  digests.
- The worker rechecks, before dispatch: the admission switch, that the version is still usable (not failed, retired or
  blocked) and its access roles against the roles recorded at submission. Results are rechecked on every read through
  `authorization.readable_simulation`.
- Known gap: losing the "submit untrusted code" permission between submission and dispatch is not detected, because
  the worker has no current view of the caller's roles. Closing it belongs to the revocation design.

### 6.14 Testing

- **Test cluster.** The throwaway SLURM cluster (`tests/fixtures/slurm_cluster/`) gains a second account, a sandbox
  partition and a **fake run command**: a script at the run command's configured path that honors the §7 contract
  (arguments, outputs, exit codes, version) but runs the runner in an ordinary process instead of a VM. No root helper
  and no `sudo` rule exist there. `SlurmBackend` gains the sandbox fields (partition, QOS, user, key); tests never
  branch on the backend kind. End-to-end tests then exercise the real route: classification, second account, `sbatch`,
  polling, collection, publication, results download and cancel.
- **The fake run command exists only in the throwaway Docker test cluster.** It is never installed on a real node:
  running glue code without a VM there would break the strategy's "never fall back" rule. `SlurmBackend`'s sandbox
  fields are absent for the real-cluster backend, so sandbox tests do not run under `--slurm-backend cluster`. If
  `fake` mode is ever pointed at the real cluster (the `test` namespace is used there too), the job finds no fake run
  command there and fails, so it fails closed. `fake` is also refused with `namespace=prod`.
- **The fake run command can also misbehave on request** (malformed archives, links, oversize members, a forged
  `result.json`, a hang, a workflow error, output over the limit, a refusal, and `output.tar` or the run directory itself replaced by a symlink into the
  ordinary tree) so the collector's refusals are tested against SLURM-produced runs.
- **Collection in tests.** The test cluster has no Kubernetes, so the collector's validation code sits behind one
  interface with two implementations (Proposed: `sandbox_collector` = `k8s` (default) or `local`). `local` runs the same
  validation in a local process; it is for tests and development only and is refused with `namespace=prod`. The Job's
  spec is unit-tested the way the existing build Jobs are (`tests/simulation/test_convert_job.py`): no secret volumes,
  no service-account token, not privileged, bounded resources.
- **Runner tests.** `tests/environments/test_runner.py` gains cases for glue registration with the switch on, for
  "no link found" with it off, and for `local:!` still failing.
- **Refusal tests** prove that no refused or sandbox-classified submission reaches the ordinary route: autospecced
  spies on the ordinary simulation service, `ensure_image`, the builders and the read-back record no calls, including
  after a retry, a worker restart and with the sandbox off.
- **Unchanged behavior.** The existing suite passes unchanged; trusted and anonymous submissions get the same
  responses as before.
- **What tests cannot show.** No test here proves VM isolation. That comes from the host track's qualification and an
  independent review.

## 7. The launch helper contract

This is the interface between the two tracks. **It is written as its own document,
[`launch-helper-contract.md`](launch-helper-contract.md) (2026-12-22), and both the fake and the real helper are tested
against it.** That document has the exact rules and values. This section gives the reasons, and where the two differ, the
contract is right.

**Starting point.** The sandbox repository's `fc-jail` (root helper, jailer, no network device, read-only drives,
vsock agent, lifetime limit, cleanup timer), `lib/fc_guest.py` (the host end of vsock) and `run-omex.sh` (one archive
per microVM) already cover much of this. Its runner account `fcrun` plays the role of the sandbox account. The contract
below is what they must become.

**Two programs, one of them privileged.** The host track installs two root-owned programs on every sandbox node:

- **The root helper** (`fc-jail` as it becomes): the only privileged step, reached only through `sudo`.
- **The run command** (Proposed name: `fc-compose-run`): unprivileged, run by the SLURM job as the sandbox account. It
  carries out one run: checks the contract version, asks the root helper to boot, streams the inputs in over vsock,
  waits, streams the output back, asks the helper to stop, and writes the three outputs below. It grows out of
  `run-omex.sh` and `lib/fc_guest.py`.

Compose's job script calls only the run command.

**Privilege (decided 2026-12-21): a narrow `sudo` rule to one fixed helper.** The rule has `fc-jail`'s existing form:
`<sandbox account> ALL=(root) NOPASSWD: /usr/local/sbin/fc-jail`. Root does only five things: install an approved
disk, build the jail and boot the VM, report its status, stop it, and clean up. **Root never streams files and never
reads a byte the guest produced.** The unprivileged run command does that over the VM's vsock socket, which only the
calling account can reach (`fc-jail` already sets that ACL). The helper's argument checking is the attack surface,
because a compromised sandbox account can call it with crafted arguments. So the helper:

- takes names and numbers, never paths;
- refuses its debugging features (`--console`, `stop --keep`) to the sandbox account;
- acts only on the caller's own VMs;
- holds every VM within the profile's bounds, and refuses to boot one if the job's own CPU or memory limit is smaller
  than the profile's request, or missing;
- works out which SLURM job a VM belongs to from the calling process's cgroup, not from an argument.

The rule reaches nothing else, in particular not the repository's single-file runner (`run-untrusted.sh`), because the
strategy forbids standalone scripts.

**Version.** The contract has a version number, which the run command and the helper each report through a `version`
subcommand. The job script checks the run command's before anything else, and the run command checks the helper's before
booting. A mismatch fails with a distinct exit code, so a node with old tooling fails the run instead of misreading it.

**Invocation.** The job script runs the run command with arguments Compose generated: the run directory, the VM disk's
SHA-256, a resource profile name, and the wall-time budget in seconds. Nothing else is configurable from the job. The
run command refuses a run directory outside `<base>/sandbox/<namespace>/runs/`. The helper boots only a disk whose
digest is on Compose's approved-disks list and whose bytes match, installed into its root-owned local image directory
(§6.10).

**Inputs (in the run directory, written by Compose).** `request.json` (the input's filename and type, end time, batch
flag, checkpoint interval, trace context) and an `input/` folder containing only the submitted file. Any `glue/` modules
stay inside that archive, where the runner finds them. The run command streams the input into the guest. Nothing is shared or mounted between host and guest.

**Inside the guest.** A fresh microVM per run, never reused; no network device; the VM disk read-only; private scratch;
no credentials. The guest runs the image's own Compose runner (`/opt/compose-api/runner.py`, the same command the
ordinary job script runs) on the input with `COMPOSE_RUNNER_GLUE=1` set, and nothing else. The runner itself registers
the glue classes (§6.3); the host tooling does not touch Python's import path. The guest's agent accepts no other
command. The host tooling keeps no copy of the runner and builds no environment of its own: both come from the VM
disk.

**Outputs (written into the run directory by the run command).**

- `output.tar`: the guest's `output/` folder as an uncompressed tar stream, bounded in size. Nothing on the host
  unpacks it.
- `guest.log`: the runner's combined output, streamed out as it runs. A log over 10 MiB keeps its start and its end.
- `result.json`: the facts the root helper reports about the VM (whether it booted, how it stopped, whether its cgroup
  ran out of memory, timings), the workload's exit code and any out-of-memory kill inside the guest, as the agent
  reported them, whether output collection completed, and the byte counts and SHA-256 of `output.tar` and `guest.log`.

**How far `result.json` can be trusted.** The store is root-squashed, so root cannot write into the run directory.
Everything there is written by the sandbox account and is only as trustworthy as that account. A forged `result.json`
can at most misreport the submitter's own run. Compose cross-checks it with SLURM's final state for the job: a job
SLURM reports as timed out, out of memory, cancelled or failed is never `COMPLETED` (§6.8). The helper's root-owned log
on the node stays as independent evidence for audits.

**SLURM tracking (decided 2026-12-21).** Two requirements:

1. A VM never outlives its SLURM job.
2. A VM's CPU and memory stay within what SLURM allocated to its job, so SLURM never overbooks the node.

`fc-jail` today puts each VM in its own cgroup under `/sys/fs/cgroup/firecracker/`, outside the job's cgroup, which
meets neither requirement.

- **Preferred mechanism:** the jailer places the VM's cgroup under the job's cgroup (`--parent-cgroup`), so SLURM's
  accounting and its teardown of the job cover the VM too. This must be checked against SLURM's cgroup v2 layout on the
  sandbox nodes (H1, H2).
- **Fallback, if nesting does not work:**
  - The job requests the CPUs and memory the profile sets for it (the VM's plus overhead), and holds them while the VM
    lives.
  - The helper records the VM's job at boot.
  - The root `gc` timer stops any VM whose job no longer exists, at its next pass (every minute today).

Either way, the run command has the helper stop the VM however the run ends. The job script never calls the helper; it
only passes SIGTERM on to the run command.

**Exit codes (of the run command).** Zero when it did its job, whatever the workload's outcome (which is in
`result.json`). Distinct non-zero codes for "contract mismatch", "refused", "infrastructure failure" and "cleanup
failed", so Compose can tell a bad request from a broken node.

**Stopping.** On SIGTERM (from `scancel` or SLURM's time limit) the run command has the helper destroy the VM, and
finishes `guest.log` and `result.json` within 20 seconds, which is shorter than SLURM's kill delay. It copies no output,
because §6.9 would not publish it. Its own deadline works the same way, and ends the workload before SLURM's limit.

**Cleanup.** Every exit path destroys the VM, its scratch and its jail. The root `gc` timer catches what a killed job
left behind. After a failed cleanup the helper boots no more VMs on that node until the leftover is gone, because a VM
that would not stop may still be running and using memory. The helper keeps its own root-owned log on the node's local disk: run id, SLURM job, digests, start, end,
outcome, cleanup result. No payloads.

**Host requirements (for UCHHPC):**

- KVM and Firecracker's production host settings;
- cgroup v2, with SLURM limiting each job's CPUs and memory through it, and its layout open to the nesting check above;
- a SLURM `KillWait` of at least 30 seconds, and a time limit of at least 68 minutes on the sandbox partition;
- the jailer and local scratch;
- the sandbox account and the `sudo` rule above;
- the store mounted **root-squashed** on every sandbox node (a requirement, not only today's setting): if a guest
  escapes to root on a node, it can read only world-readable files and write nothing on the store, and in particular
  cannot replace the images that trusted runs execute. A mount without root squash is not requested;
- the sandbox tree as a sibling of the namespace directory (§6.6);
- **requested:** if the storage can export a subdirectory, sandbox nodes mount only the sandbox tree
  (`<base>/sandbox/`), still root-squashed, and not the rest of the store. Even world-readable ordinary files are then
  out of reach from those nodes;
- the namespace directory closed to the sandbox account, because today the ordinary tree is world-readable. This is
  needed even with the sandbox-only mount, because the sandbox account also logs into the submit host, which mounts
  the whole store;
- the service group able to read and delete in `runs/`.

## 8. Tracks and milestones

Every Compose milestone ships to production with the sandbox `off`; deploying it changes nothing for users.

**Track C: Compose (no host needed)**

| Milestone | Contents | Done when |
|---|---|---|
| C0 Decisions and contract | Record the 2026-12-20 and 2026-12-21 decisions in the strategy (G7 row, adapter row, routing row, specifying-components row); update `docs/goals.md` G6/G7 and strategy decision 3; write the helper contract (§7) as `docs/sandbox/launch-helper-contract.md` | Reviewed by Jim and the host-track owner |
| C1 Permission and switches | `untrusted_code_role`, the capability, `sandbox_mode`, sandbox settings, the admission switch with its endpoint and CLI command | Refusals for 401/403/409 tested; `/auth/me` shows the capability |
| C2 Classification | The routing decision (§6.2), glue rules (§6.3), `execution` parameter, labels, response metadata, client regeneration and CLI output | Every refusal in §6.2 tested; nothing staged on refusal; trusted submissions unchanged |
| C3 Dispatch | `route` column, sandbox queue, sandbox simulation service and job script, cancel routing, test cluster's second account, partition and fake run command | A glue run reaches the fake run command on the test cluster through the sandbox account; spies show no ordinary-route calls |
| C4 Collection | Sandbox poller, leased collection step, the collection Job and its `local` test counterpart, the worker's re-check and publication, final status rules, ingester skip, "collecting" stage | A glue run's results download through the existing routes; malformed-output cases are rejected; the Job spec carries no secrets or token |
| C5 VM disks | Disk preparation Job and command, digest recording, the approved-disks list, "no prepared disk" refusal | A prepared disk for a test version is recorded, listed as approved, and its digest reaches the job script |
| C6 Web app | Badge, reason, stage, capability-gated controls, rerun with explicit version | `make webapp-check`; screenshots |
| C7 Runner glue support | Runtime contract 3 in `runner.py` and `pixi.py`, contract-2 versions still accepted everywhere, the "runner predates glue" refusal | Runner tests in §6.14 pass; existing contract-2 versions still run and pass compliance |

C1, C2 and C7 can proceed in parallel after C0; C3 needs C2; C4 needs C3; C5 can start after C1; C6 needs C2 and C4.
Before the pilot, a new `registry_env` version is built with contract 3 and prepared as a VM disk.

**Track H: host (separate plan, UCHHPC/sandbox repository)**

| Milestone | Contents | Gate |
|---|---|---|
| H0 Ask | Send UCHHPC the list in §7's host requirements, the partition/QOS, the second account, storage permissions (root-squashed store, sibling sandbox tree, closed namespace directory) and the `sudo` rule | Starts now |
| H1 Helper and guest | Consolidate the three copies of the tree into one native tree; split the work into the root helper (`fc-jail`: approved-disk install, boot, stop, cleanup) and the unprivileged run command (from `run-omex.sh` and `lib/fc_guest.py`: streaming, `output.tar`, `guest.log`, `result.json`); harden the helper's argument checks for the sandbox account; nest VMs in the SLURM job's cgroup or add the job-tied `gc` fallback; install approved disks by digest; drop the runner copy and the separate environment build; restrict the `sudo` rule; make the other changes the [contract](launch-helper-contract.md) needs: the `version` commands, the `tar` command, the disk's label, mount options and use as the workload's root, VM ids from the SLURM job, the job size check, a stop that never waits for another VM's boot, a log that keeps its start and end, out-of-memory kills inside the guest reported, no new VMs after a failed cleanup, and disks named `<sha256>.ext4`, which `fc-jail`'s 61-character limit refuses today | Needs C0's contract |
| H2 Node | One KVM node in the sandbox partition, set up and qualified, including the cgroup nesting check and proof that `scancel` and a time limit leave no VM running | Needs UCHHPC's yes |

**Trial (tracks meet), in two steps, both run by an administrator through the API.**

1. **Trusted run.** One node, one fresh VM, `registry_env@N` prepared as a VM disk, and the COPASI phase-cycle
   compliance case (`compose_api/registry/compliance/pbsim-common/copasi-phase-cycle/case.yaml`) submitted with
   `execution=sandbox`. Retrieve results through the API and compare them with `reference.csv` at the case's
   tolerances (relative 1e-6, absolute 1e-4). Verify ownership, no network, cleanup, the helper's record, and that
   `scancel` and a time limit leave no VM running.
2. **Glue run.** The same, on a `registry_env` version built with runner contract 3 and prepared as a VM disk, with a
   trivial adapter in `glue/` (for example a step that doubles its input) wired between registered components and
   addressed `local:glue.<module>.<Class>`. Submitted without `execution`, so automatic routing must send it to the
   sandbox and say why. The adapter's output must match the expected values, and the run record must carry the glue
   file's digest. This proves on real hardware the path the trusted run never touches: classification, glue
   registration by the runner, and collection of a glue run's results.

Passing both shows feasibility for those environments, not safety for untrusted code (strategy). Step 2 needs C7 and
a contract-3 version; step 1 does not wait for them.

**Pilot.** Pilot researchers get "submit untrusted code" and run glue adapters. Gate, from the strategy: an approved
host operating model, an independent security review (of the helper, the guest channel and the collector), evidence
of isolation and recovery, a proven admission switch, and incident ownership decided.

## 9. What does not change

- The trusted route: submission, validation, image handling, SLURM, monitoring, ingestion and results, for anonymous
  and signed-in callers alike.
- Builder versions: their current route is untouched by this work. Their move to groups with sandboxed code is a later
  plan, after sharing is designed.
- Curated, SED-ML, suite and compliance submissions: unchanged and never routed to the sandbox in the first release
  (Proposed: they carry no glue code, and none of them passes `execution`).
- Public `JobStatus` values, existing operation ids, and pbest's four calls.

## 10. Left to the builder

- Module and class names, the exact shape of the routing decision type, and where the collector's code lives.
- Exact glue limits, within the Proposed values or with a stated reason. The contract fixes the output, log and time
  limits.
- The test cluster mechanics for a second account and partition, within the `SlurmBackend` field rule.
- How the "collecting" stage is exposed on the simulation detail, without new public status values.

## 11. Open items to revisit

Raised in the design conversation and deliberately not decided. None blocks the Compose track.

- **Kubernetes mounts and NFSv3 (raised 2026-12-21).** The store is mounted over NFSv3
  (`kustomize/overlays/compose-api-rke/compose-api-home-pv.yaml`), which has no per-mount credentials: the server
  trusts the uid and gid the client sends, and a pod spec chooses them. The API's service account can create Jobs, and
  the namespace admits privileged pods for the trusted builder, so inside Kubernetes file permissions are not a
  boundary against a compromised API. That was true before this work, and the collection Job's design does not rely on
  it: its parsing step mounts nothing. Options to consider later: a second PersistentVolume for only the sandbox tree,
  mounted read-only by the collection Job's `stage` step; NFSv4 with Kerberos; separating the privileged builder from
  the namespace the API controls. Bring this to the security review before the pilot.
- **Incident ownership** (strategy, still open). Needed before the pilot.
