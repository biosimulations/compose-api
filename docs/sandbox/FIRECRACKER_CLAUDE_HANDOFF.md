# Compose API sandbox discussion handoff

**17 December 2026 · Working context for joint design review**

Read the [background, goals and strategy](background-goals-and-strategy.md) first. Use the
[conversation starter](CLAUDE_CODE_PROMPT.md) to resume the discussion. The goal is agreement on
product behavior before implementation planning. Earlier execution plans are historical proposals.

## How to use this handoff

Review the adapter example together. Then ask what a second researcher would need to verify the first
researcher’s result. Compare reading a selected output, rerunning a fixed version and modifying a copy.
Record agreements, disagreements and the evidence needed to resolve them in the shared strategy.
No private notes or access to a sandbox host are needed to participate.

## Where the discussion stands

A researcher wants to run a process-bigraph experiment using a component they wrote or selected.
They should be able to repeat it with new data without managing images or rebuilding the environment
themselves. Firecracker is the chosen isolation technology. Dedicated hosts still require HPC approval.

| Topic | Current position |
|---|---|
| Python execution | Firm boundary. Compose owns the runner. The supported roles are process, step, emitter and composite. Never offer standalone script, module, shell or command execution. A package containing `main()` is not automatically excluded. |
| Trust | Validate the graph structurally. Evaluate executable components and all dependencies for trust. Scientific correctness is a separate question. |
| Ownership | Owner-only use is the conservative starting proposal. Named collaboration and public release are separate questions. Neither is approved. |
| Environment creation | Compose prepares reusable versions on behalf of users. A user need not explicitly initiate a build. |
| Routing | Automatic isolation is provisional. Explicit sandbox selection for eligible trusted work is reasonable. No override or fallback may put unvetted work on SLURM. |
| Private catalog | Preferred direction. Treat user components as untrusted, named and versioned private entries. Whether every submission needs registration remains open. |
| Builder versions | Undecided. Compare retaining the vouched-person exception, moving it into isolation or transitioning gradually. Do not assume a migration or permanent exemption. |
| Permissions | A user-facing, independently enforced workload policy is required. Keep network, external retrieval, filesystem and resource permissions at the level of a placeholder. |

## The next design conversation

Start with a researcher who changes a short adapter frequently. The adapter connects two registered
components. It initially needs only packages already present in the environment. Later it requires a
different version of a scientific library.

**Should the adapter become a private catalog entry before its first run?** Compare the consequences
for the researcher, including the first submission, a one-line edit and a reproducible rerun.

- Explicit registration gives a stable component identity. It adds a step before experimentation.
- Automatic registration preserves identity with less friction. It can accumulate unwanted versions.
- Supplying code with a single run may avoid rebuilding. It requires separate source provenance and
  dependency checks. The code still forces isolation even if the base environment is trusted.

A catalog entry describes the software and its owner. A pinned commit or content digest identifies the
exact source. An environment version captures the resolved combination. The run record ties these to
the inputs and outcome. Preserve these distinctions whichever user experience is chosen.

**Keep these questions separate.** Registration is a product choice. Deriving a version from an existing
environment is an optional build optimization. The resolver might prefer an existing lock, update packages
when constraints require it and try a pristine resolution on conflicts. Each changed environment gets its
own lock and checks. Never mutate the parent or relax security to recover from a failed build.

## Decisions to revisit one at a time

1. Which sources belong in the first release? Consider GitHub, PyPI and conda-forge. Direct uploads of
   files, source archives, directories or wheels remain undecided. Clarify how users declare dependencies.
2. Should users select a catalog entry version, a repository and commit, or a default? Who approves
   changes to a default? Distinguish a new submission from replaying an earlier run. An upstream change
   alone is neither catalog approval nor an instruction to change existing versions.
3. Which current builder workloads require ordinary HPC resources? What would researchers lose if all
   experimental components ran in isolation?
4. What should revocation do to queued work, active jobs, cached images and previous results? Who can
   retain, inspect or delete each resource, including the audit record?

A restricted language for transformations or control flow is a future research topic outside this discussion.

## Repository evidence to check

At the discussion baseline, Compose API code matched main `a0450ff7`. Recheck the current checkout.
The following references are starting points for reading the code, not implementation assignments.

| Question | Where to look |
|---|---|
| How do catalog entries become eligible for composition? | [Manifest loading](../../compose_api/registry/manifest.py), [access rules](../../compose_api/registry/access.py) and [composition lifecycle](../../compose_api/environments/lifecycle.py). Listed entries do not automatically qualify. |
| What happens when no version is supplied? | [Submission](../../compose_api/api/routers/simulation.py), [version selection](../../compose_api/environments/versions.py) and [run creation](../../compose_api/simulation/handlers.py). A named environment uses its designated default, which may differ from the newest. |
| Where can package code execute? | [Environment resolution](../../compose_api/environments/service.py), [build and inspection](../../compose_api/simulation/build_k8s.py), [hosted builders](../../compose_api/environments/builder.py) and [builder policy](../plan-builder-versions.md). Check resolution, installation and inspection before assuming isolation begins at dispatch. |
| Where does execution begin and end? | [Worker](../../compose_api/simulation/submission_worker.py), [runner](../../compose_api/environments/runner.py), [monitor](../../compose_api/simulation/job_monitor.py), [authorization](../../compose_api/authorization.py) and [results](../../compose_api/api/routers/results.py). |

If available, consult the native `Bare-Metal-Ubuntu-Linux/` tree in the separate UCHHPC/sandbox repository.
An earlier inspection of the native development branch found local launch and guest tooling. It did not establish remote
orchestration, native qualification or compatibility with arbitrary Compose versions.

## Boundaries for eventual production review

Preserve existing eligible runs while sandbox admission is off. Require isolation throughout build,
inspection, testing and execution. Reuse authorized immutable artifacts and start a fresh VM for each
run. Protect availability with quotas, suspension and revocation. Treat guest output as untrusted
and publish success only after validated results are retrievable.

Separate user progress and diagnostics from independently generated security audit records. Operators
need to investigate or stop a job without routine access to private research data. A successful reference
case would demonstrate feasibility. Multi-user access requires separate isolation and recovery evidence.
