# Sandbox first release: design

**Design · 20 December 2026 · Novrus Shehaj, with Claude Code**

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

- Any path on which code from a `glue/` module, or any run classified as needing the sandbox, reaches SLURM's ordinary
  partition, the privileged builder or the privileged read-back, including on retry, resume or a disabled sandbox.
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
- **The UCHHPC/sandbox repository is not checked out here.** Its current state (the Dec 17 plan describes `fc-jail`,
  a vsock guest agent and `run-omex.sh` on a development branch) is unverified. This design constrains it only through
  the contract in §7.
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
   in and holds "submit untrusted code"; admissions are open; `registry_env@7` is ready and has a prepared VM disk;
   no public visibility was requested. Nothing has been staged yet.
2. The handler stages the files and inserts the simulation and its submission with `route=sandbox`, the sandbox queue,
   ownership (private), labels `environment_version=registry_env@7` and `execution=sandbox`, and the glue digests.
   The response carries `execution=sandbox` and the reason.
3. The submission worker claims the row, rechecks admission and the version, and dispatches through the sandbox
   simulation service: the second SSH identity uploads the inputs into the sandbox run directory and `sbatch`es the
   sandbox job script to the sandbox partition. The run's `HpcRun` has `backend="sandbox"` and its SLURM job id.
4. The job, running as the sandbox account on a KVM node, calls the launch helper with the run directory and the VM
   disk. The helper boots a fresh microVM with no network device, streams the inputs in, waits within the time limit,
   streams `output.tar` back and writes its own `result.json`. The VM is destroyed.
5. The sandbox poller sees the job end. It does not report `COMPLETED`. The run enters collection.
6. The collector reads `output.tar` in user space under strict limits, validates every member, writes accepted files
   into the run's ordinary experiment directory, builds `results.zip`, registers datasets with sizes and hashes it
   computed, records Compose's own job events, and only then sets the final status.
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
- Proposed limits: at most 32 modules, 256 KiB each, 1 MiB in total.
- Compose never imports, executes or parses glue code beyond reading its bytes and hashing them. It does not check
  that the class exists; a missing class fails inside the VM.
- Each glue file's SHA-256 is recorded on the run (Proposed: in the submission request record and as an
  `input`-kind dataset attribute), with the archive's own digest.
- Inside the guest, `glue/` is placed on Python's import path for the runner only. This is part of the helper
  contract (§7), not something Compose's runner does on the ordinary route.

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
  every submission and every dispatch, set by application developers through an admin-only endpoint and CLI command
  (Proposed: holders of `admin_role`). Stopping admissions refuses new sandbox submissions with 409 and holds queued
  sandbox submissions without dispatching them. Runs already on SLURM continue and are collected; cancelling them is
  a separate action. Trusted simulations are untouched. The switch and VM disk preparation (§6.10) belong to the
  strategy's "administer" permission, which today is `environment_admin_role` (the tenant's `admin` in production).
  Not `admin_role`: production leaves it unset on purpose because it reads every private simulation, and operators
  must be able to stop work without gaining access to private research data (strategy).

### 6.5 Dispatch: the second account

- **Identity.** New settings for a second SSH identity (Proposed: `sandbox_submit_user`, `sandbox_submit_key_path`,
  `sandbox_submit_known_hosts`, same host and port as `slurm_submit_*`), plus `sandbox_slurm_partition`,
  `sandbox_slurm_qos` and the helper path. `SimulationServiceHpc` already takes its SSH provider as a constructor
  argument; the sandbox simulation service is an instance (or thin subclass) bound to the sandbox identity, so
  `find_simulation_job`, `submit_simulation_job` and `cancel_simulation_job` all act as the sandbox account.
- **Route on the submission.** `ORMSubmission` gets a `route` column (`slurm` default, `sandbox`), added by an
  idempotent revision. The worker selects the simulation service by route and never by anything else. A row with a
  route the worker does not know is left alone and reported, never dispatched.
- **Invisible to older code.** A column alone does not protect a rollback: code from before this work claims rows by
  state, lease and due time only (`hpc_db.claim_submissions`), so after a Flux rollback an old pod would `sbatch` a
  sandbox row on the ordinary partition. Sandbox submissions therefore move through their own state values, outside
  `ACTIVE_SUBMISSION_STATES` (Proposed: `sbx_requested`, `sbx_submitting`, `sbx_collecting`), so older code never
  claims them. Older monitors already ignore runs whose backend has no registered poller. An older stale-submission
  check may fail a queued sandbox row; that fails closed.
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
  sandbox partition and QOS and the VM profile's CPUs and memory plus the helper's overhead, then runs the helper.
  It does not run Singularity, write `events/`, announce artifacts or build `results.zip`. Those move to Compose
  (§6.8), because anything the sandbox account can write is treated as untrusted.
- **Run record.** `complete_submission` stores `backend="sandbox"`, `external_id` = the SLURM job id, and
  `slurmjobid` as usual. The ordinary SLURM polling path skips non-`slurm` backends already.

### 6.6 Storage layout

Proposed, to be confirmed with UCHHPC:

- **Sandbox run directories** live in their own tree under the namespace (helpers in `hpc_utils.py`, e.g.
  `<base>/<namespace>/sandbox/runs/<experiment_id>/`), owned by the sandbox account. That account has no access to the
  ordinary tree (`sims/`, `images/`, `staging/`, other namespaces).
- **The ordinary tree is world-readable today** (staging writes 0644/0755; the job script runs `chmod -R a+rX` on
  outputs so the API can serve them). Keeping the sandbox account out therefore needs a directory permission at the
  top of the ordinary tree that denies it traversal, for example the namespace directory owned by the service group
  with mode 0750 and the sandbox account outside that group. This goes on the list for UCHHPC.
- **VM disks** live in their own folder (Proposed: `<base>/<namespace>/sandbox/disks/<sha256>.ext4`), written by the
  service account and read by the root-owned helper. The sandbox account needs no access to them or to `images/`,
  which also holds private-repository versions' images stored by hash.
- **Published results** go into the run's **ordinary** experiment directory (`sims/experiment-<id>/`), created and
  written by Compose after validation; no SLURM job ever writes there for a sandbox run. The results, datasets and
  compliance routes then work unchanged, because they already look there.
- The raw sandbox run directory is deleted after publication. Proposed: kept for 7 days after a failed or rejected
  collection, for diagnosis by operators, then deleted.

### 6.7 The launch helper contract

See §7. Compose's side: the job script passes only paths and values Compose generated; Compose reads only
`result.json`, `output.tar` and `guest.log` back, and treats all three as untrusted.

### 6.8 Status, collection and publication

- **Sandbox poller.** Registered with `JobMonitor.register_backend("sandbox", …)`. It polls through the sandbox
  identity (Proposed: because `sacct` may not show another account's jobs). While the job is pending or running it
  reports SLURM's state. When the job ends, whatever SLURM says, the poller reports the run as still `RUNNING` and
  marks it due for collection. The public status values do not change.
- **Collection is leased and resumable.** A collector (Proposed: a step of the submission worker, reusing its lease
  machinery, with the submission's state extended by `collecting` and `published`) takes due runs. If the API restarts
  mid-collection, another worker resumes it; publication is idempotent.
- **Validation** reads `output.tar` member by member without extracting it, in a subprocess with CPU, memory, time and
  file-descriptor limits and no service credentials. It accepts only regular files and directories with canonical
  relative paths under `output/`; it rejects links, devices, FIFOs, absolute paths, `..`, duplicates (including case
  collisions), oversize members and any trailing data. Any violation rejects the whole archive. Proposed limits follow
  the Dec 17 plan (512 MiB archive, 128 MiB per file, 10,000 members), adjustable in settings.
- **Publication.** Compose writes accepted files with fixed modes into the ordinary experiment directory, builds
  `results.zip` from them, registers one dataset per file with the size and SHA-256 it computed, registers the input
  and `guest.log` (as a `log` dataset, labelled as produced by the guest), and writes Compose's own `job.start` /
  `job.end` / `artifact.written` events through `api_events.py`. Then, in one transaction, it sets the final status.
- **Final status.** `COMPLETED` only if: the helper's `result.json` reports a normal stop with exit 0, the archive
  validated, and publication succeeded. Otherwise: `TIMEOUT` if SLURM or the helper reports the time limit,
  `CANCELLED` if cancelled, `OUT_OF_MEMORY` if the helper reports it, and `FAILED` with a reason for everything else
  (including a rejected archive). A guest's exit claim never turns a failure into success.
- **Ingestion.** The file-tailing `EventIngester` skips sandbox runs. The first release ingests no guest engine events
  (Proposed); the run page shows Compose's dispatch, SLURM and collection events.
- **"Collecting results"** is visible as a stage on the run's detail (Proposed: the same way submission state is shown
  behind `submitting` today), without a new public `JobStatus` value.

### 6.9 Cancellation and time limits

- Cancel routes by backend before the existing "no SLURM id" check in `handlers.cancel_simulation`: a sandbox run is
  cancelled with `scancel` through the sandbox identity. A queued sandbox submission is withdrawn as today.
- The time limit follows the existing `time_limit_minutes` policy, capped by a sandbox ceiling setting. The helper
  enforces the limit inside the job independently and stops the VM before SLURM's own limit, leaving time to stream
  bounded output back (§7).
- Output from a cancelled or timed-out run is not published as a success. Proposed for the first release: nothing is
  published from such runs except `guest.log`; partial checkpoints come later.

### 6.10 Environment VM disks

- A VM disk is prepared from an existing **ready, trusted environment version's SIF**: the SIF's filesystem repacked
  as a read-only ext4 image (Proposed: `unsquashfs` then `mkfs.ext4 -d`, which runs no code from the image and needs no
  root). Using the SIF's own bytes means the sandbox runs exactly what HPC would.
- Preparation is an explicit administrator action (Proposed: an endpoint and CLI command), run as an ordinary SLURM job
  on the trusted build path, never on the sandbox route. Compose records the disk's SHA-256 and size on the version's
  image record, and the job script passes that digest to the helper, which refuses a disk whose bytes do not match.
- Only prepared versions accept sandbox runs (§6.2). Builder versions, prebuilt simulators and private-repository
  versions are not prepared in the first release.
- Whether the guest's root is the disk itself or the helper's own root with the disk mounted read-only is the helper's
  decision (§7). The disk is never writable.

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
  partition and a **fake launch helper**: a script at the helper's configured path that honors the §7 contract but runs
  the runner in an ordinary process instead of a VM. `SlurmBackend` gains the sandbox fields (partition, QOS, user,
  key); tests never branch on the backend kind. End-to-end tests then exercise the real route: classification, second
  account, `sbatch`, polling, collection, publication, results download and cancel.
- **The fake helper exists only in the throwaway Docker test cluster.** It is never installed on a real node: running
  glue code without a VM there would break the strategy's "never fall back" rule. `SlurmBackend`'s sandbox fields are
  absent for the real-cluster backend, so sandbox tests do not run under `--slurm-backend cluster`. If `fake` mode is
  ever pointed at the real cluster (the `test` namespace is used there too), the job finds no helper and fails, so it
  fails closed. `fake` is also refused with `namespace=prod`.
- **The fake helper can also misbehave on request** (malformed archives, links, oversize members, a forged
  `result.json`, a hang, a non-zero exit) so the collector's refusals are tested against SLURM-produced runs.
- **Refusal tests** prove that no refused or sandbox-classified submission reaches the ordinary route: autospecced
  spies on the ordinary simulation service, `ensure_image`, the builders and the read-back record no calls, including
  after a retry, a worker restart and with the sandbox off.
- **Unchanged behavior.** The existing suite passes unchanged; trusted and anonymous submissions get the same
  responses as before.
- **What tests cannot show.** No test here proves VM isolation. That comes from the host track's qualification and an
  independent review.

## 7. The launch helper contract

This is the interface between the two tracks. It is written as its own short document before either side is built,
and both the fake and the real helper are tested against it. The outline below is what it must settle; values are
Proposed.

**Invocation.** The sandbox job runs one fixed, root-owned command (through a narrow `sudo` rule or equivalent that
UCHHPC approves), with arguments Compose generated: the run directory, the VM disk path and its expected SHA-256,
a resource profile name, and the wall-time budget in seconds. Nothing else is configurable from the job. The helper
refuses paths outside the sandbox tree and disks whose digest does not match.

**Inputs (in the run directory, written by Compose).** `request.json` (the input's filename and type, end time, batch
flag, checkpoint interval, trace context) and an `input/` folder containing the submitted file and any `glue/`
modules. The helper streams these into the guest; nothing is shared or mounted between host and guest.

**Inside the guest.** A fresh microVM per run, never reused; no network device; the VM disk read-only; private scratch;
no credentials. The guest runs Compose's runner on the input with `glue/` on the import path, and nothing else. The
guest's agent accepts no other command.

**Outputs (written into the run directory by the helper).**

- `output.tar`: the guest's `output/` folder as an uncompressed tar stream, bounded in size. The helper does not unpack
  it.
- `guest.log`: the runner's combined output, truncated at a bound.
- `result.json`, written by the helper from what it observed on the host, not from what the guest said: whether the VM
  booted, whether the workload stopped by itself, its exit code, whether the time limit or a cancellation stopped it,
  whether memory was exhausted, whether output collection completed, the byte counts and SHA-256 of `output.tar` and
  `guest.log`, and timestamps.

**Exit codes.** Zero when the helper did its job (whatever the workload's outcome, which is in `result.json`);
distinct non-zero codes for "refused", "infrastructure failure" and "cleanup failed", so Compose can tell a bad request
from a broken node.

**Stopping.** On SIGTERM (from `scancel` or SLURM's time limit) the helper stops the workload, collects bounded output
if the guest is responsive, destroys the VM and writes `result.json`, all within a fixed grace period shorter than
SLURM's kill delay. The helper's own deadline ends the workload before SLURM's limit.

**Cleanup.** Every exit path destroys the VM, its scratch and its jail. The helper keeps its own root-owned log on the
node: run id, digests, start, end, outcome, cleanup result. No payloads.

**Host requirements the helper assumes** (for UCHHPC): KVM, Firecracker's production host settings, cgroup v2, the
jailer, local scratch, and the sandbox account unable to traverse the ordinary store tree (§6.6: today that tree is
world-readable, so this needs a directory permission at its top), while the API's user can read and delete in the
sandbox tree.

## 8. Tracks and milestones

Every Compose milestone ships to production with the sandbox `off`; deploying it changes nothing for users.

**Track C: Compose (no host needed)**

| Milestone | Contents | Done when |
|---|---|---|
| C0 Decisions and contract | Record the 2026-12-20 decisions in the strategy (G7 row, adapter row, routing row, specifying-components row); update `docs/goals.md` G6/G7 and strategy decision 3; write the helper contract (§7) as `docs/sandbox/launch-helper-contract.md` | Reviewed by Jim and the host-track owner |
| C1 Permission and switches | `untrusted_code_role`, the capability, `sandbox_mode`, sandbox settings, the admission switch with its endpoint and CLI command | Refusals for 401/403/409 tested; `/auth/me` shows the capability |
| C2 Classification | The routing decision (§6.2), glue rules (§6.3), `execution` parameter, labels, response metadata, client regeneration and CLI output | Every refusal in §6.2 tested; nothing staged on refusal; trusted submissions unchanged |
| C3 Dispatch | `route` column, sandbox queue, sandbox simulation service and job script, cancel routing, test cluster's second account, partition and fake helper | A glue run reaches the fake helper on the test cluster through the sandbox account; spies show no ordinary-route calls |
| C4 Collection | Sandbox poller, leased collector, validator, publication, final status rules, ingester skip, "collecting" stage | A glue run's results download through the existing routes; malformed-output cases are rejected |
| C5 VM disks | Disk preparation job and command, digest recording, "no prepared disk" refusal | A prepared disk for a test version is recorded and its digest reaches the job script |
| C6 Web app | Badge, reason, stage, capability-gated controls, rerun with explicit version | `make webapp-check`; screenshots |

C1 and C2 can proceed in parallel after C0; C3 needs C2; C4 needs C3; C5 can start after C1; C6 needs C2 and C4.

**Track H: host (separate plan, UCHHPC/sandbox repository)**

| Milestone | Contents | Gate |
|---|---|---|
| H0 Ask | Send UCHHPC the list in §7's host requirements, the partition/QOS, the second account, storage permissions and the helper's `sudo` rule | Starts now |
| H1 Helper and guest | Implement the §7 contract: helper, jailer setup, guest kernel and root, agent, output streaming, cleanup | Needs C0's contract |
| H2 Node | One KVM node in the sandbox partition, set up and qualified | Needs UCHHPC's yes |

**Trial (tracks meet).** One node, one fresh VM, `registry_env@N` prepared as a VM disk, and the COPASI phase-cycle
compliance case (`compose_api/registry/compliance/pbsim-common/copasi-phase-cycle/case.yaml`) submitted by an
administrator with `execution=sandbox` through the API. Retrieve results through the API, compare with the reference
at the case's tolerances, and verify ownership, no network, cleanup and the helper's record. Passing shows feasibility
for that environment, not safety for untrusted code (strategy).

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
- Exact limits (glue sizes, output caps, grace periods), within the Proposed values or with a stated reason.
- The test cluster mechanics for a second account and partition, within the `SlurmBackend` field rule.
- How the "collecting" stage is exposed on the simulation detail, without new public status values.
