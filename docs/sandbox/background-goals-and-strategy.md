# Sandbox execution for process-bigraph workflows

**Discussion draft · 17 December 2026**

A researcher should be able to run their own process-bigraph workflows in a private sandbox using Python
components they write and third-party dependencies they choose. Compose API should prepare the environment
and let the researcher reuse it across simulations.

**Question for joint review.** What should a researcher be able to share with a collaborator?
The conservative starting proposal keeps code, environments, runs and results owner-only and prevents
public release. Consider whether a collaborator needs to inspect a result, reproduce the experiment or
change the component. Each requires different permissions and exposes different data.

This draft describes the product direction and the decisions still open. It does not change current service
policy or authorize deployment.

## Background

### Where researchers get stuck

A researcher can assemble a workflow from registered components and still need a few lines of Python to
translate one component's output into another's input. Another researcher may need a solver published on
PyPI or an experimental process available only in a GitHub repository. Both need to try the workflow
before they can supply evidence that it works.

Today, Compose API can select or compose an environment, resolve its dependencies, build an image, inspect
its components and run compliance cases. It also manages simulation submissions, job status, cancellation,
datasets and results. These capabilities give researchers a consistent way to run approved software.
They also give us a foundation for supporting experimental work.

The limitation is where code can safely execute. The ordinary SLURM path relies on controls over admitted
software and users. The [builder-version workflow](../plan-builder-versions.md) makes a narrow exception
for administrator-vouched people working with commits from a registry entry's own repository. The design
allows these restricted versions on ordinary HPC. Whether to retain this exception, migrate those builds and runs to
the sandbox, or allow a transition period remains open. Compare isolation, workload requirements and
operational cost before deciding. The exception cannot cover arbitrary submissions from other users.

The [submission route](../../compose_api/api/routers/simulation.py) can already find a covering
environment or call `mash_up_for` and schedule a build when none exists. A sandbox policy applied
only at job dispatch would miss that build. Even a request with no explicit environment needs an
authorization and trust decision before any build can begin.

The risk begins before a simulation starts. Resolving a dependency, installing a package or importing a
component to discover its interfaces can execute code. The risk continues after a run ends, when Compose
processes output files and returns them to the researcher.

### How this fits the existing strategy

[Strategy decision 3](../strategy.md#4-decision-3--registered-simulators-only-on-the-trusted-tier)
identifies the need for isolation when a composite includes code outside the reviewed registry.
That need applies even when only the person who submitted the code can run it.

The [existing goals](../goals.md) leave three questions for maintainers.

- **G5 — Reusable adapters.** A researcher can experiment with a private adapter. A generally useful
  adapter can later enter the registry through review.
- **G6 — Registered execution.** Preserve the existing trusted tier. Approve a separate policy before
  accepting code from people the service has not vetted.
- **G7 — One service.** Keep the same submission and results experience across clients. Decide how a
  separate isolation backend fits the existing commitment to a single service.

## Product direction

| Status | Decision |
|---|---|
| Decided | Researchers choose components. Compose prepares the environment on their behalf. Supported sources and submission formats remain open. |
| Decided | Environment versions are reusable. A researcher can run many simulations without explicitly requesting a build for each one. |
| Decided | Compose controls the process-bigraph runner. User code participates through a process, step, emitter or composite. Users cannot invoke standalone scripts, modules, arbitrary commands or shells. |
| Decided | Firecracker is the isolation technology. Dedicated host availability and operating arrangements still require HPC approval. |
| Provisional | Compose selects isolation automatically when required. Users may also request sandbox execution for an eligible trusted workflow. They cannot override mandatory isolation. |

A package may contain a `main()` function. Its presence is irrelevant to admission because Compose never
offers it as a user-selectable entry point. A component can still execute arbitrary code during import or use.

## Goals

| Goal | What success looks like |
|---|---|
| **Make experimentation possible** | A researcher can submit a workflow with a new Python adapter or third-party component without first publishing it in the trusted registry. |
| **Make runs reproducible** | A researcher can identify the exact environment, component revisions, workflow code and inputs behind a result. A changed dependency produces a distinguishable version. |
| **Make reuse safe** | Repeating a workflow with different data can reuse an authorized environment. Each simulation starts with fresh execution state and cannot see earlier scratch files. |
| **Protect people and infrastructure** | A workload cannot use another user's private environment, read their artifacts, acquire service credentials or reach the ordinary scheduler through a fallback. |
| **Preserve the Compose experience** | A user can tell whether a workflow is waiting for a build, running, collecting results or blocked. They can cancel it and retrieve authorized results through the existing clients. |
| **Support scientific verification** | A researcher can compare their own results with a reference while keeping the workflow private. Passing a scientific test never grants permission to run on ordinary HPC. |
| **Keep the service available** | One user's builds, simulations or retained outputs cannot consume the entire service. Operators can stop affected work without disabling trusted simulations. |

## Strategy

### Derive environment trust from executable components and dependencies

A process-bigraph document describes an execution graph. Compose validates its structure and resolves
its references. Researchers do not need a maintainer to vet the scientific arrangement of the graph.
Two graphs can wire the same authorized components differently without a new trust review.

Evaluate the code available to the runner, including installed packages, transitive dependencies and any
additional Python supplied with the run. One unvetted component requires isolation for the entire run.
Apply that boundary before dependency resolution, installation, inspection or testing can execute code.
Block unknown or conflicting provenance. If isolation is unavailable, refuse the request before accepting
work. Never fall back to a privileged builder, privileged inspection or SLURM.

Keep ownership, visibility, execution trust, readiness and scientific verification independent. A private
environment can be ready, scientifically verified and still restricted to the sandbox. A trusted version
can become unavailable after a security incident. Promotion requires source review and a fresh trusted build.

### Give researchers a private catalog of components

**Preferred proposal, still open.** Extend the registry model with private, versioned entries for
user-supplied components. Each entry would identify its owner, source, dependencies and process-bigraph
interfaces. Private entries start untrusted and stay out of the shared catalog. Registration would give
the researcher a stable name to reuse. Commit IDs and content hashes would still identify the exact bytes.

Today, Compose combines the maintained manifest with catalog entries and uses registry membership to
compose environments. A private catalog could reuse this model without adding personal software to the
service-wide manifest. Decide whether to register components explicitly, create entries automatically
on submission or permit small adapters to travel with one run. Ordinary supporting libraries can appear
in the dependency lock without each becoming a user-managed component.

Candidate sources include GitHub repositories, PyPI and conda-forge packages. Support for single Python
files, directory archives, source distributions and wheels remains open. The source format never grants
permission to run a standalone program.

### Separate what a researcher requests from what actually runs

Today a named environment without a version uses its designated default, which may differ from the newest
version. Compose records the selected environment version on the simulation. Choosing defaults for
individual components is a broader Compose API question.

**Proposed principle.** Let a researcher request a particular catalog version or fully qualified repository
and commit, or use a defined default. If the client offers “latest”, specify whether that means the
latest approved catalog version or the current upstream revision. Record the actual environment version, resolved component revisions,
dependency lock, runner identity and input digests in the run manifest. A reproducible rerun uses the
recorded selection, subject to current access and revocation checks.

Consider a registered COPASI component, a private adapter and a third-party solver.

| Situation | Proposed behavior |
|---|---|
| First request | Explain why isolation is required. Find or build a compatible private environment on the researcher's behalf. |
| Same components, different data | Reuse the authorized environment version in a fresh microVM. |
| The researcher edits the adapter | Record a new component version or run-local source revision, depending on the registration policy. |
| A newer component becomes available | An upstream commit alone does not change an existing environment. A researcher may adopt a private revision or maintainers may approve a new curated version. New requests follow the applicable selection policy. |
| A dependency is quarantined | Block new use, including queued runs and cached copies. Explain the restriction without disclosing private source details. |

### Keep environment derivation optional

The goal is reproducible reuse. Compose can satisfy it by finding an eligible existing environment or
building a new one from the requested components. A possible optimization across Compose API is to derive
a new version from a compatible environment. Prefer inherited dependency versions while honoring hard
constraints. Allow necessary changes, record them in a new lock and check the resulting version independently.
Never modify the parent.

If the inherited lock conflicts, try a fresh resolution under the same access, trust and isolation rules.
An authorization failure cannot trigger a less restrictive path. Whether to reuse a lock, image layers or
both depends on measured build cost and reproducibility. Derivation is not a prerequisite for sandboxing.

### Reuse environments while isolating every execution

Compose should own authorization, environment versions, job history and publication of results. The
Firecracker service should own local admission, disposable microVMs, resource enforcement and cleanup on
dedicated hosts outside ordinary SLURM scheduling.

Use separate isolation for building and running. Start with prepared environments to establish the execution
boundary. Supporting arbitrary dependencies also requires an approved way to obtain, install and inspect
packages without exposing production credentials or privileged builders. Keep unsupported sources disabled.

Each run gets a fresh microVM, a read-only environment, private writable space and only its authorized
inputs. Keep service credentials and shared host filesystems outside the guest.

**Workload permissions and restrictions.** Publish a user-facing policy covering outbound requests,
listening for connections, disk writes and resource limits. Address how to prevent a remote URL from
supplying different code after review. The sandbox must enforce it independently
of submitted code. Specific permissions and exceptions remain open.

### Keep access narrow throughout the resource lifecycle

Existing [simulation access rules](../../compose_api/authorization.py) allow public runs, and
[registry roles](../../compose_api/registry/access.py) can restrict who uses a component. Neither
alone answers whether a colleague may execute code submitted by another researcher.

Under the owner-only proposal, require sign-in and enforce ownership in the API. A sandbox role alone gives no access to another user's
work. Keep private resources out of other users' listings and reject attempts to read, copy or rerun them
by ID. Reject requests to set public visibility both at submission and later. Recheck access when queued
work starts and when results are retrieved.

Treat permission to execute custom Python inside an environment as potential access to everything the code
can read there. Hiding an image download button cannot protect proprietary packages installed in that image.
Any future sharing would require a separate policy decision and security review.

Limit concurrent builds, compute time and retained storage per user. Give operators the authority to stop
abusive work without automatically granting access to private research data.

### Evaluate collaboration separately from publication

Suppose a researcher wants a colleague to verify a plot. What is the least access the colleague needs?

| Research goal | Option to evaluate | Risk to address before enabling it |
|---|---|---|
| Inspect a result | Share a selected output with a named reader. | Output may contain private inputs or executable content. |
| Reproduce a run | Permit a named colleague to rerun one pinned version. | The colleague could expose new data to someone else's code. Decide whose data, quota and permissions apply. |
| Change a component | Allow an explicit copy into the colleague's own catalog. | Check source access and licensing. The copy remains untrusted and changes cannot affect the original. |

These options can be evaluated independently. Permission to read a result should never imply permission
to run code. Public catalog publication requires a separate decision.

### Distinguish observability from auditing

Researchers need progress, failure reasons and resource usage. Operators need enough information to
diagnose delays and capacity problems. Show which stage is active even if detailed engine events arrive
only after the run.

Security reviewers need an independent record of who requested what, which permissions and policy applied,
which versions ran, where and when execution occurred, and who accessed or revoked artifacts. Compose and
the host must generate this record independently of guest reports. Avoid recording private payloads or
credentials. Decide separately who can read and delete code, environments, results, logs and audit records,
and how long each should be retained.

### Make results trustworthy to retrieve

Treat guest files, logs and events as untrusted. Compose validates returned data, creates the downloadable
archive and determines the job's final state. Show success only when authorized users can retrieve the
accepted results. Clearly label any recoverable output from a timed-out or cancelled run as incomplete.

Keep execution success separate from scientific correctness. A successful run may still disagree with a
reference result. Preserve enough provenance for a researcher to investigate either outcome.

### Future research outside this investigation

A restricted expression language or DSL might eventually handle data transformations or limited control
flow without custom Python. Its safety properties and isolation requirements would need separate evaluation.

## Scope for a first release

**Proposed starting point.** Give each pilot researcher a private environment based on the same approved
template. Each can test their own Python adapter within a workflow. This lets researchers try custom code
before Compose supports building environments from third-party packages.

**Evidence needed before a pilot.** Ask HPC and security administrators to confirm dedicated KVM hosts,
network isolation, capacity, private storage, patching and incident ownership before host-dependent work.
A local VM boot leaves three questions unanswered. Can Compose deliver the exact environment version,
control the run remotely and recover private results after a failure?

A proposed administrator trial would use one approved host, one disposable VM, one numbered
`registry_env` and the [COPASI phase-cycle case](../../compose_api/registry/compliance/pbsim-common/copasi-phase-cycle/case.yaml).
Retrieve the results through the API, compare them with the reference and verify ownership and cleanup.
Passing would demonstrate feasibility for that environment.
It would not establish safety for unvetted software or multiple tenants. Opening access requires an
approved host operating model, independent security review, evidence of isolation and recovery, and a
way to suspend sandbox admissions while preserving ordinary service.

If dedicated hosts are unavailable, keep sandbox execution disabled. Product design, authorization
decisions and review of the user experience can continue independently.

## Decisions to settle before writing an implementation plan

| Decision | Starting proposal | What could change it? |
|---|---|---|
| How do researchers specify components? | Let a workflow reference one of the owner's existing versions or include a dependency declaration. | A researcher may want to reuse one dependency set across several workflows. |
| When may Compose start a build automatically? | Reuse an eligible version automatically. Show source revisions, expected cost and any approval needed for a new build. | Expensive builds or scarce capacity may justify explicit confirmation or a spending allowance. |
| Which source types belong in the first self-service release? | Choose a representative adapter and compare package-based and upload-based delivery. | A representative research workflow may require an installable dependency from day one. |
| How should automatic routing appear in existing clients? | Explain the selected route and allow an explicit request for isolation. | A change in runtime, cost or supported features may require confirmation before submission. |
| What happens after revocation? | Stop new use immediately. Distinguish access withdrawal from suspected compromise. | Security and research-data owners must agree on active jobs, retained results, review and deletion. |
| How should private catalog entries be created? | Compare explicit registration, automatic registration and run-local code. | Frequency of edits, build cost and the need for a reusable identity may favor different approaches. |
| What should happen to builder versions? | Evaluate retaining, migrating or phasing out the exception. | Compare real builder workloads with sandbox capacity and access requirements. |
| How do component defaults work? | Preserve explicit pins and record the resolved selection. | Decide who sets defaults and how fresh submissions differ from reruns across Compose API. |
| Who operates the service? | HPC owns dedicated host availability and maintenance. Compose and sandbox maintainers own their respective services. | Administrators must confirm capacity, responsibilities, incident response and the conditions for accepting user workloads. |

**Suggested first discussion.** A researcher edits a small adapter between two registered components.
Should Compose register each edit automatically, ask the researcher to register it or keep it with the run?
Consider how they would repeat yesterday’s run after changing the adapter today. The
[discussion handoff](FIRECRACKER_CLAUDE_HANDOFF.md) and [Claude Code prompt](CLAUDE_CODE_PROMPT.md)
use this example to explore the tradeoffs.
