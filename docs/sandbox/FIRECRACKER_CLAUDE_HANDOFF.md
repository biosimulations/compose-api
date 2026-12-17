# Compose API sandbox handoff to Claude Opus 5.5

Prepared by Astra · 17 December 2026 · Architecture and production planning

## Start here

Help maintainers decide how Compose API can safely run **process-bigraph workflows containing user code and third-party dependencies**. Firecracker on dedicated HPC-managed hosts is the selected isolation technology. Keep one Compose API experience for environment discovery, submission, monitoring, cancellation and results.

Start with a design discussion. Review the proposed product flow, security boundaries and production gates below against the current repositories. Explain tradeoffs and recommend the smallest useful first release. Do not implement, enable services, submit jobs or contact administrators on the strength of this handoff.

The four answers below are the product owner's latest direction. They take precedence over conflicting proposals in [Astra's detailed integration plan](FIRECRACKER_INTEGRATION_PLAN.md). Everything labeled proposed remains open to review. No production approval or host availability is implied.

## 1. Product owner decisions

| Question | Owner's answer | Design consequence |
|---|---|---|
| Can users create their own environments? | **Yes.** Users specify components from GitHub, PyPI or supplied code. Compose should build the environment. The exact interaction needs more discussion. | Support personal, private environments. Decide how users describe components, versions, dependencies and source files. Do not assume every source is supported at launch. |
| Are environments reusable? | **Yes.** A user may never explicitly request a build. The system can build on their behalf. | Resolve or create an immutable environment version and reuse it for many independent runs. A build button or builder role must not be a prerequisite for every future user. |
| Should routing be automatic? | **Reasonable for now.** Compose decides when isolation is mandatory. Users may also request sandbox execution for trusted workflows. | Treat automatic routing as provisional. Explicit HPC selection can never override mandatory isolation. |
| Can users run standalone Python? | **Never.** Support process-bigraph and Python used in connection with process-bigraph. | Accept processes, steps and adapters referenced by a workflow. No standalone script endpoint, shell, notebook execution service or user-selected command, including in later phases. |

**Important distinction.** A valid process-bigraph component can perform arbitrary computation when imported or called. Workflow validation enforces the product contract. Firecracker, credential isolation, network controls and resource limits must contain the code even when it is malicious. The sandbox repository's single-file launcher is outside the Compose product.

## 2. Proposed user experience

A researcher submits a process-bigraph document referencing a registered COPASI component, a custom Python adapter and a third-party solver from GitHub. Compose identifies the required components, checks permissions and marks the entire workflow sandbox-only.

1. Resolve the authorized inputs to immutable source identities. For example, resolve a GitHub ref to a full commit and a PyPI requirement to a locked distribution with verified hashes. Treat uploaded source as private content with its own digest.
2. Look for an authorized, compatible environment version. If none exists and builds are allowed, create one durable build request. Show the simulation as waiting for its environment. Concurrent equivalent requests within the same tenant can join it.
3. Build and inspect in isolation. If a dependency is unsupported, resolution fails or the build exceeds limits, explain the failure and stop. Do not silently change dependencies or send the work to the ordinary builder.
4. Run the workflow in a **fresh microVM** using the approved read-only environment. Return validated datasets and a downloadable results archive through Compose API.
5. A second simulation using the same inputs and environment can reuse the immutable artifact. It receives fresh writable storage, processes and execution identity.

**Recommended starting point for discussion.** Keep small workflow-specific adapters in the submitted archive. Build a reusable version for installed components and dependencies. This avoids rebuilding an entire environment after every adapter edit. If user code must be installed as a package, include its digest in the build identity. Record both the exact environment and the run-local source digests for reproducibility.

## 3. Extend the existing architecture

Inspection baseline in Compose API was branch `feat/sandbox-execution` at `19b6cf0f`, with code matching main `a0450ff7` including PRs #622 and #627. Sandbox was `platform-dirs` at `73e79f0`. Recheck revisions and local instructions before relying on these observations. Paths below are relative to `compose_api/` unless indicated.

| Boundary | Current implementation | Proposed extension |
|---|---|---|
| Selection | `api/routers/simulation.py` can infer a mash-up before final validation. `registry/access.py` filters private entries. | Classify all code and dependencies before inference can trigger a build. Recheck the resolved version before admission and dispatch. |
| Environment lifecycle | `environments/service.py`, `pixi.py` and `lifecycle.py` resolve, build, inspect and launch compliance cases. | Reuse version records and lifecycle concepts. Add isolated resolution, build, inspection, test and retirement paths with separate artifact provenance. |
| Existing builders | `environments/builder.py` orchestrates restricted GitHub builds. `simulation/build_k8s.py` includes privileged builds and read-back plus constrained private artifact conversion. | Preserve reviewed paths. Never route arbitrary submissions through those workflows, including lock, inspection, export, image adoption and retry paths. |
| Dispatch | `simulation/handlers.py` stages inputs and records submissions. `submission_worker.py::_advance` currently prepares images and dispatches to SLURM. | Persist backend, owner, build dependency, attempt identity and policy decision. Branch before ordinary image preparation. Fence older workers before accepting sandbox rows. |
| Monitoring | `simulation/job_monitor.py::register_backend` supports other pollers. HpcRun already carries backend and external ID. | Add a Firecracker client, reconciliation and collection. Keep the public job status nonterminal until publication succeeds. |
| Retrieval | `observability/` and `api/routers/{results,datasets}.py` expose events, datasets and files. | Reuse authorized routes with a private publication boundary. Never expose raw guest streams or trust guest-generated job records. |

Keep the Compose client and policy in Compose API. Keep the host service, journal, guest, jail and native packaging in `~/sandbox/Bare-Metal-Ubuntu-Linux/`. Local scripts and the in-guest agent already support vsock and disposable VMs. A remote execution service still needs development. Preserve Kubernetes responsibilities for existing workloads. No temporary Kubernetes sandbox backend.

## 4. Routing and environment availability

| Workload | Proposed route |
|---|---|
| Approved registry workflow | Existing HPC route by default. Permit explicit isolation only for mapped, authorized versions. |
| Administrator-vouched builder's own restricted version | Existing hosted builder and ordinary HPC exception under current maker, environment-admin, provenance and private-role checks. No automatic extension to unrelated code. |
| User adapter, uploaded component or unvetted direct or transitive dependency | Entire workflow requires sandbox execution. Build in isolation if needed and authorized. |
| Missing, contradictory or revoked provenance | Block until resolved. Never reinterpret missing metadata as trusted. |
| Standalone Python or arbitrary command | Reject regardless of role or backend availability. |

Preserve the proposed production default `sandbox_backend="none"`. Refuse sandbox-required work before durable staging or job creation when disabled. The earlier explicit environment and version requirement remains useful for the pilot. Later automatic selection must pin the exact version before execution. Decide how omitted execution, explicit HPC and explicit sandbox are represented without breaking existing clients.

Model ownership, visibility, trust, build readiness, availability and verification independently. A verified private environment can remain untrusted. A ready version can be quarantined. Passing scientific tests never promotes code. Require maintainer review of source and dependencies plus a fresh trusted build for ordinary HPC eligibility. Preserve the narrow December 3 builder exception in repository-root `docs/strategy.md` decision 3 and `docs/plan-builder-versions.md`.

## 5. Production security requirements

### Identity and resource authorization

Extend `authorization.py`, `registry/access.py` and `environments/versions.py`. Use Auth0 for verified identity and coarse roles, Compose API for capability checks and PostgreSQL for resource ownership, grants and quotas. Check the action, caller's relationship to the resource, current restrictions and recorded provenance together. Deny by default. Keep individual reads, SQL listings, counts and batch endpoints consistent.

| Proposed responsibility | Permitted scope |
|---|---|
| Sandbox user | Submit process-bigraph work, use authorized environments, read and cancel own runs. |
| Sandbox builder | Manage approved personal build requests and versions. System-triggered builds require a separate policy and quota check on behalf of the submitting user. |
| Reviewer and environment administrator | Review designated evidence and approve promotion through an explicit process. |
| Operator | Drain hosts, enforce capacity and terminate abusive work without routine access to private content. |
| Security administrator | Revoke grants, quarantine artifacts and disable admissions. Require audited emergency access for private data. |

These are proposed responsibilities, not finalized Auth0 roles. Extend the existing `/auth/me` capability pattern. Enforce permissions server-side on every operation. Never grant sandbox execution solely through the default user role.

- Start signed-in, private-only and individual tenant per verified issuer and subject. Give service-owned compliance runs an explicit restricted identity. Avoid existing ownerless cancellation and public visibility defaults for sandbox work.
- Separate discovery, execution, build, sharing, image download, artifact download, cancellation and retirement. Require all applicable private-source roles even for administrators. Treat arbitrary code execution inside an environment as potential read access to every installed dependency. Defer private-source sharing.
- Reauthorize queued work, artifact access and retries. Define revocation behavior for running jobs, blocked builds and retained results. Audit decisions, grants, downloads and interventions without logging credentials or private payloads.

### Containment, artifacts and availability

- Separate build and run VMs. No guest credentials, shared host filesystem, host mounting of guest-written filesystems or run networking. Prefer approved offline dependencies first. Private sources and networked acquisition require separate designs.
- Use restricted mutual TLS from Compose to approved hosts and bounded vsock transfer to guests. Bind each request to tenant, attempt, permitted operation, artifact digest and expiry. No host access to the production registry or shared store.
- Keep trusted images, quarantine images, staging and results in independently protected storage. Authorize cache hits. Verify digests and provenance before reuse. Reserve capacity before writes and evict only idle artifacts.
- Validate names, types, counts, sizes, schemas and event provenance before publication. Compose owns job identity, status, datasets and ZIP construction. Reject forged job events and unsafe files. Serve only accepted content.
- Persist inputs until confirmed handoff. Retain bounded host output after VM teardown until acknowledgment or expiry. Make retries and collection idempotent. Recover after a crash between storage and database commit. Never mark a timeout, cancellation or partial result successful.
- Enforce per-run CPU, memory, time, disk and output ceilings, per-tenant build and execution concurrency, queue, compute and storage budgets, and independent host-wide limits. Count retained outputs separately. Set actual limits using measured workloads and administrator-approved capacity.
- Provide emergency controls for tenant suspension, environment quarantine, host drain and global admission shutdown. Continue safe reconciliation and cleanup after disabling new work.

## 6. Delivery sequence and production gates

| Stage | Outcome and evidence required |
|---|---|
| 1. Policy and disconnected preparation | Define authorized workflow inputs, trust decisions, ownership and version reuse. Test with a future fake, including cross-tenant denial, disabled mode, malicious outputs, quota races, revocation and zero calls to forbidden paths. Preserve ordinary and vouched-builder behavior. |
| 2. HPC decision and qualification | Seek a written D17 decision in parallel with planning. Require dedicated x86_64 KVM hosts outside SLURM, named operators, network and storage approvals, patching and incident ownership. If delayed or denied, stay disabled. |
| 3. First connected feasibility test | After approval and native qualification, use one host, one disposable VM, one mapped numbered `registry_env` and only the `pbsim-common/copasi-phase-cycle` compliance case. Retrieve results through the API, compare scientific reference output, prove isolation, acknowledgment and cleanup. |
| 4. Administrator pilot | Exercise prepared environments first. Verify cancellation, checkpoints, host loss, restarts, failure recovery, real authorization, CLI and browser behavior. Add workflow-bound Python adapters after profile review. |
| 5. System-managed builds | Add isolated third-party builds, dependency provenance, private reusable versions, concurrent build deduplication and compliance testing. Prove that untrusted artifacts cannot reach privileged infrastructure. |
| 6. Controlled tenant expansion | Require independent security review, two-tenant isolation tests, abuse controls, operational drills and approved resource budgets. Expand gradually. Defer public sharing until separately approved. |

The native runner copy matched Compose at inspection, but the pinned engine and schema versions differed. Native package closure and final root and environment image hashes remain unqualified. Require a matched workload drive and full native suite and audit evidence. A successful boot alone cannot clear this gate.

## 7. What Claude should address first

Walk through one user's first submission, a repeat submission with a different input, and a dependency revocation while jobs are queued. Identify every decision that creates a build, grants access, reuses an artifact or stops work.

Recommend answers to these open design questions without reopening the prohibition on standalone Python.

1. Should users declare components inside the workflow archive, through a separate personal environment specification, or through both interfaces? How does Compose distinguish data, run-local glue and installable packages?
2. Which sources and build operations should the first self-service release allow? How should users see proposed dependencies, expected resource cost and build failures before expensive work starts?
3. How should Compose identify reusable versions, handle concurrent first submissions, and rebuild after dependency or runner changes? What happens when a build fails or an artifact expires?
4. How should automatic routing interact with existing clients, private repositories, explicit HPC requests and the vouched-builder exception?
5. Which rights survive role withdrawal, and which events require immediate termination, quarantine or denial of access to existing results?

Return a high-level recommendation, the smallest safe production scope, key tradeoffs and remaining owner decisions. Keep proposed implementation work separate from observed repository behavior and completed verification.
