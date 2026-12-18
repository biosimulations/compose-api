# Sandbox and trust: positions from the 2026-12-18 discussion

**Status: Jim Schaff's positions, for joint review** with Novrus Shehaj, Alex Patrie and Eran Agmon. They respond to
the open questions in [PR #639](https://github.com/biosimulations/compose-api/pull/639)
(`docs/sandbox/background-goals-and-strategy.md`). This is still the requirements and strategy phase: nothing here is
an implementation plan, and nothing changes current service behaviour. Where a position revises an earlier one, the
earlier one is struck through, not deleted.

Sources weighed: #639's strategy (its handoff as background only), the Firecracker prototype in `UCHHPC/sandbox`, and
the current code on `main`. Recently merged work (builder versions, access roles, `restricted_to`) is treated as
current practice, not as settled policy.

## Principles

- **Trust belongs to code, not to people.** Vouching for a person or a lab cannot make their code trusted: a
  dependency, or code written with an AI assistant, can bring in something nobody reviewed, innocently.
- **Untrusted code runs in the sandbox, as the standard way of working,** not as an exception granted to vetted
  people. The service decides isolation from the code that will run, never from a role the caller holds.
- **Nothing built on the untrusted path runs outside the sandbox.** Code reaches ordinary HPC only by being promoted:
  reviewed, then rebuilt on the trusted side.

## Positions

| Topic | Position |
|---|---|
| Sources | GitHub, PyPI, conda-forge, and uploads. Uploads are new: an upload is identified by its content digest, and installing one runs untrusted code, so it happens in the sandbox |
| Builds | An untrusted (private) build needs no administrator's confirmation when it builds and runs in the sandbox; quotas limit it. Trusted environments and registry entries are approved by administrators, who also manage the versions of code promoted to trusted |
| Defaults | Administrators set the defaults of trusted environments and entries, as today. **The owner sets and moves the defaults of their own private entries and environments.** Every run records the exact version it used, and a rerun uses that record, not the current default |
| Access | Private only, for now. Sharing with named users or groups may come later and is not designed in now |
| Builder versions | The current route stays until the sandbox exists: it is a practical workaround for the missing sandbox. It will likely become a **named group tracked in the database** (for example, a lab) within which untrusted objects can be shared. A group grants access and sharing, never trust: its members' code still runs only in the sandbox |
| Permissions | Separate permissions for: **look** (read a run and its results), **run trusted** (approved environments), **submit untrusted code** (the sandbox), **build trusted** (propose versions and pin moves) and **administer** (approve, set defaults, quarantine). No user-facing "sandbox role": isolation follows the code, and the service's own identities (to the sandbox hosts, the build runners) are service or workload identities, not user roles |
| Workload limits | Network, fetching, filesystem and resources are restricted and enforced in depth: by the sandbox, the host, and the Linux account. Possibly a separate, less-privileged account for untrusted work instead of the service account. The exact limits are not decided; the sandbox must be configurable, and the contract of what a run gets is published for users |
| Operations | Capacity: the SLURM queue now (likely its own partition or QOS), fair scheduling in the application later. UCHHPC administrators patch the hosts; the application developers patch the sandbox's configuration (Firecracker and its guest) and own the switch that stops sandbox admissions. Any SLURM administrator can cancel jobs and drain nodes; some actions are also available to compose-api administrators through the CLI or web app. Incident ownership is undecided (Slack, GitHub issues, private security notices) |

## The trusted tier: registry entries

| Topic | Position |
|---|---|
| What a trusted pin may point at | A reviewed source: a tagged release, or a protected branch. Never a working branch; that code belongs in the sandbox (or, until then, on the builder-version route) |
| Who approves a pin move | ~~A second person approves every pin move.~~ **One administrator, who may be the author** |
| Third-party dependencies | **An allowlist** of well-known PyPI and conda-forge packages, trusted when pinned exactly. A package new to the allowlist needs an administrator's review before a version containing it reaches ordinary HPC. ~~A second person reviews the lock's changes.~~ **Every trusted version's lock is scanned automatically** (for example OSV, GitHub dependency review or Snyk), which learns of new problems sooner than we would; the gate blocks critical, high and known-malicious findings and records the rest. Acceptable because trusted components change rarely. The sandbox tier has no allowlist |

With one administrator approving, the trusted tier rests on administrators' judgement, on "a release, not a working
branch", on the allowlist and the scans, and on the security of the administrators' accounts.

## Revocation: parked

Revocation means withdrawing access or trust after work already exists (a person leaves, or a component is found to
be bad). It is distinct from cancelling a job and from retention schedules. Only these are decided now:

- **A quarantined component is considered bad: runs using it are stopped, sandboxed ones included.** Environment
  versions containing it cannot be built from, run or made a default; past results are labelled, not deleted.
- When a person is revoked, objects they shared with a group stay with the group, **unless the revocation is for
  cause** (suspected malice). For that case a reasonable default is to quarantine their shared objects and anything
  built on them, pending an administrator's review. Not decided.

The rest waits until groups and sharing exist. Three properties are kept from the start, because revocation is
impossible without them: a run records its owner and its exact environment version and lock; access is checked again
when queued work starts and when results are retrieved; and a version can be put in a state that blocks its use (as
`retired` already does).

## Still open

- How a researcher's adapter gets in: explicit private registration, automatic registration, or code that travels
  with one run (#639's suggested first discussion).
- G7: is the sandbox a separate tier behind the same API, or a second service?
- Whether the sandbox's SLURM partition counts as "outside ordinary SLURM scheduling" in #639's sense, and what host
  requirements (KVM, Firecracker's production host settings, a root-owned launch helper) that places on UCHHPC.
- What "somehow" means for a group keeping a revoked member's shared objects: likely that a group can own objects,
  not only be granted access to them.
