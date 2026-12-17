# Sandbox execution for process-bigraph workflows

**Discussion draft · 17 December 2026**

A researcher should be able to run a process-bigraph workflow that uses a collaborator's Python component
without first asking a maintainer to approve that component for shared HPC execution. Compose API should
prepare the environment, explain where the workflow will run, and let the researcher reproduce the result.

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
for administrator-vouched people working with commits from a registry entry's own repository. Their restricted
versions still run on ordinary HPC. That exception cannot cover arbitrary submissions from other users.

The risk begins before a simulation starts. Resolving a dependency, installing a package or importing a
component to discover its interfaces can execute code. The risk continues after a run ends, when Compose
processes output files and makes them available to other people.

### How this fits the existing strategy

[Strategy decision 3](../strategy.md#4-decision-3--registered-simulators-only-on-the-trusted-tier)
identifies the point at which isolation becomes necessary. A composite can carry a process written by a
collaborator. This proposal takes that use case as its starting point.

The [existing goals](../goals.md) leave three questions for maintainers.

- **G5 — Reusable adapters.** A researcher can experiment with a private adapter. A generally useful
  adapter can later enter the registry through review.
- **G6 — Registered execution.** Preserve the existing trusted tier. Approve a separate policy before
  accepting code from people the service has not vetted.
- **G7 — One service.** Keep the same submission and results experience across clients. Record the
  decision to operate a separate execution backend for workloads requiring isolation.

## Product direction

| Status | Decision |
|---|---|
| Decided | Researchers can specify components from GitHub, PyPI and supplied source code. Compose builds the environment on their behalf. The submission format remains open. |
| Decided | Environment versions are reusable. A researcher can run many simulations without explicitly requesting a build for each one. |
| Decided | Python is supported as part of a process-bigraph workflow, including processes, steps and adapters. Standalone Python programs, arbitrary commands and interactive shells are outside the product at every stage. |
| Decided | Firecracker is the isolation technology. Dedicated host availability and operating arrangements still require HPC approval. |
| Provisional | Compose selects isolation automatically when required. Users may also request sandbox execution for an eligible trusted workflow. They cannot override mandatory isolation. |

## Goals

| Goal | What success looks like |
|---|---|
| **Make experimentation possible** | A researcher can submit a workflow with a new Python adapter or third-party component without first publishing it in the trusted registry. |
| **Make runs reproducible** | A researcher can identify the exact environment, component revisions, workflow code and inputs behind a result. A changed dependency produces a distinguishable version. |
| **Make reuse safe** | Repeating a workflow with different data can reuse an authorized environment. Each simulation starts with fresh execution state and cannot see earlier scratch files. |
| **Protect people and infrastructure** | A workload cannot use another user's private environment, read their artifacts, acquire service credentials or reach the ordinary scheduler through a fallback. |
| **Preserve the Compose experience** | A user can tell whether a workflow is waiting for a build, running, collecting results or blocked. They can cancel it and retrieve authorized results through the existing clients. |
| **Support scientific review** | A researcher can share designated verification evidence with a reviewer. Passing a scientific test never grants permission to run on ordinary HPC. |
| **Keep the service available** | One user's builds, simulations or retained outputs cannot consume the entire service. Operators can stop affected work without disabling trusted simulations. |

## Strategy

### Let the workflow drive environment creation

A researcher starts with a scientific question and a set of components. Compose should explain what it
needs to build, whether an existing version can be reused and why a particular execution route is required.
A missing dependency or denied permission should identify what the researcher can change.

Consider a workflow that combines a registered COPASI component, a small Python adapter and a solver from
GitHub. The following is the proposed experience.

| Situation | What Compose should do |
|---|---|
| First submission | Check access, identify the solver revision and dependencies, and prepare a private environment in isolation. Explain why the whole workflow requires the sandbox. |
| Same workflow, new input data | Reuse the authorized environment version and start a fresh microVM. Keep the two runs and their results separate. |
| Only the adapter changes | If the adapter travels with the workflow, record its new digest and reuse the environment. If it must be installed, build a new version. |
| The solver's branch advances | Keep the original run tied to its recorded commit. Make an upgrade visible and deliberate. |
| A dependency is quarantined | Block new use, including queued runs and cached copies. Explain the restriction without exposing private source details. Apply the incident policy to active runs and existing results. |

The main choice is where to draw the line between code that travels with a run and code installed into
a reusable environment. Keeping small adapters with the workflow makes iteration faster. Installing a
component makes more sense when it needs dependencies or will be reused across workflows.

### Make trust a property of the whole workflow

Check the selected version, user-supplied code and direct and transitive dependencies before allowing any
operation that could execute them. A single unvetted component requires isolation for the whole workflow.
Unknown or contradictory provenance blocks execution until resolved. If isolation is unavailable, explain
the refusal before accepting work. Never retry it on SLURM.

Keep ownership, visibility, execution trust, readiness and scientific verification independent. A private
environment can be ready, scientifically verified and still restricted to the sandbox. A trusted version
can become unavailable after a security incident. Promotion requires source review and a fresh trusted build.

### Reuse environments while isolating every execution

Compose should own authorization, environment versions, job history and publication of results. The
Firecracker service should own local admission, disposable microVMs, resource enforcement and cleanup on
dedicated hosts outside ordinary SLURM scheduling.

Use separate isolation for building and running. Start with prepared environments to establish the execution
boundary. Supporting arbitrary dependencies also requires an approved way to obtain, install and inspect
packages without exposing production credentials or privileged builders. Keep unsupported sources disabled.

Each run gets a fresh microVM, a read-only environment, private writable space and only its authorized
inputs. Run VMs have no network access, service credentials or shared filesystem. A valid process-bigraph
component can still perform arbitrary computation. The workflow format alone cannot make that code safe.

### Keep access narrow throughout the resource lifecycle

Begin with signed-in users and private environments. Roles grant broad capabilities. Ownership, explicit
grants, source restrictions and current resource state determine which environment, run or artifact a
person may use. Recheck access when queued work starts and when results are retrieved.

Treat permission to execute custom Python inside an environment as potential access to everything the code
can read there. Hiding an image download button cannot protect proprietary packages installed in that image.
Defer cross-user sharing until maintainers can explain and enforce that boundary.

Limit concurrent builds, compute time and retained storage per user. Give operators the authority to stop
abusive work without automatically granting access to private research data.

### Make results trustworthy to retrieve

Treat guest files, logs and events as untrusted. Compose validates returned data, creates the downloadable
archive and determines the job's final state. Show success only when authorized users can retrieve the
accepted results. Clearly label any recoverable output from a timed-out or cancelled run as incomplete.

Keep execution success separate from scientific correctness. A successful run may still disagree with a
reference result. Preserve enough provenance for a researcher to investigate either outcome.

## Scope for a first release

**Proposed starting point.** Let a small group of authorized researchers use a prepared private environment
with a workflow-bound Python adapter. This tests the value of custom code without requiring a general
package acquisition service. It leaves the goal of system-managed third-party builds open and visible.

An administrator trial with one known environment and a reference case would establish feasibility.
It would not establish safety for unvetted software or multiple tenants. Opening access requires an
approved host operating model, independent security review, evidence of isolation and recovery, and a
way to suspend sandbox admissions while preserving ordinary service.

If dedicated hosts are unavailable, keep sandbox execution disabled. Product design, authorization
decisions and review of the user experience can continue independently.

## Decisions to settle before writing an implementation plan

| Decision | Starting proposal | What could change it? |
|---|---|---|
| How do researchers specify components? | Let a workflow reference an existing version or include a dependency declaration. | Researchers may need to manage a shared dependency set independently of individual workflows. |
| When may Compose start a build automatically? | Reuse an eligible version automatically. Show source revisions, expected cost and any approval needed for a new build. | Expensive builds or scarce capacity may justify explicit confirmation or a spending allowance. |
| Which source types belong in the first self-service release? | Start with workflow-local adapters, then assess pinned public packages and repositories. | A representative research workflow may require an installable dependency from day one. |
| How should automatic routing appear in existing clients? | Explain the selected route and allow an explicit request for isolation. | A change in runtime, cost or supported features may require confirmation before submission. |
| What happens after revocation? | Stop new use immediately. Distinguish access withdrawal from suspected compromise. | Security and research-data owners must agree on active jobs, retained results, review and deletion. |
| Who operates the service? | HPC owns dedicated host availability and maintenance. Compose and sandbox maintainers own their respective services. | Administrators must confirm capacity, responsibilities, incident response and the conditions for accepting user workloads. |

**Suggested first discussion.** Choose one real workflow that researchers cannot run today. Identify the
smallest piece of custom code it needs, what must be installed, who may read the environment and what the
researcher expects to reuse. Use that example to decide whether the proposed first release solves a useful
problem before committing to an implementation plan.
