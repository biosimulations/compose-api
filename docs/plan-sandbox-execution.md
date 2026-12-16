# Plan: run workflows in a sandbox through compose-api

**Created 2026-12-04** on branch `feat/sandbox-execution` @ `2d7b847`, cut from `origin/main` (merge of release
0.7.125). The same text is in `.agents/SANDBOX_EXECUTION_PLAN.md` (`.agents/` is git-ignored, `.gitignore:237`) and
in `docs/plan-sandbox-execution.md`.

**Revised 2026-12-08: the sandbox is Firecracker on dedicated hosts (option B).** You chose Firecracker for two
requirements: an isolated sandbox that needs **no filesystem sharing** with its host, and **untrusted end-user code
from many tenants**. Of the two Firecracker designs weighed that day, B (Firecracker microVMs on dedicated bare-metal
hosts outside Kubernetes, started by a small host agent) was chosen over A (Kata Containers with Firecracker in RKE2)
as the more secure (D10). The gVisor version of this plan is kept beside this file as
`SANDBOX_EXECUTION_PLAN.gvisor-2026-12-07.md`.

**Status 2026-12-16.** Nothing in this plan is implemented. `feat/sandbox-execution` matches `origin/main`
(`a0450ff7`). Every checklist item is open. Production stays on `sandbox_backend="none"`.

**What the switch changes.** Steps 1 and 3–5 are meant to go through the executor seam, which does not know the
runtime. Step 2 keeps that seam, but its Kubernetes Job spec and the `k8s` setting are superseded by the new step
2b. Steps 6–8 are written for Firecracker, and step 9 (end users and tenants) is new. Four step 0 decisions are
reopened (D0, D4, D9, D13), because end-user code from many tenants is outside what they allowed.

**What this plan covers.** Everything needed to run workflows "in a sandbox" from the API, CLI and web UI, then
connecting the Firecracker hosts (step 8) and opening the sandbox to end users (step 9). Each code step ships behind
a setting that defaults to off (`sandbox_backend="none"`), so each PR merges without changing production behaviour.

The use cases, as given:

- **(2)** Workflow authoring with trusted components, but needs custom glue code/adapters.
- **(1)** Publish user-supplied/untrusted process-bigraph components (build/test/verify/curate/trust). Start with a
  trusted registry entry. Treat `biosim_toolkit` as if it were untrusted (make a copy if needed). b, c and d can be
  developed independently.
  - **1a** Administratively add it to the registry with a flag that says untrusted. The user doesn't upload; an
    admin stays in the loop.
  - **1b** Build the environment in a sandbox until we consider it trusted.
  - **1c** Test the untrusted environment in a sandbox with supplied test code.
  - **1d** Run process-bigraph workflows in a sandbox using the untrusted environment.
- **(3)** *Added 2026-12-08.* Run untrusted end-user code for many tenants, each run isolated from every other run
  and from the service.

**Not in this plan:**
- Private environments and ACLs. They are already on `main`: `access_role`, `registry/access.py`,
  `docs/plan-private-repo-usage.md`, and ownership stamped at submit.
- Running untrusted code on HPC.
- Automating promotion from untrusted to trusted.
- gVisor, Kata with QEMU, and Kata with Firecracker in RKE2 (option A): weighed and not chosen (D10).

## The rules every step protects

> 1. Code from an untrusted entry, or user code, **never** reaches the privileged builder (`build_k8s.py`), the
>    privileged read-back, or SLURM. If no sandbox is configured, the request is refused (409) before anything is
>    staged. It never falls back to those paths.
> 2. **Nothing a sandbox sends back is trusted.** Files cross the microVM boundary only as byte streams over vsock.
>    Trusted code reads them in user space, with size caps, and accepts regular files and directories only. No host
>    mounts a filesystem a guest wrote, and no filesystem is shared between a host and a guest.
> 3. **A run's microVM belongs to one tenant and one run.** It is never reused, holds no credentials, and has no
>    network device.

Every step below has at least one test that would fail if one of these broke. Rules 2 and 3 are tested from step
2b on; until a host exists, they are properties of the request compose-api sends and of the reader it runs.

---

## Facts checked 2026-12-04 (on `origin/main` @ `2d7b847`)

Line numbers are as of `2d7b847`. Recheck them against current `origin/main` before citing them in a later step.

| Fact | Where |
|---|---|
| No sandbox code exists yet. The untrusted tier is parked until "a composite can carry a process a collaborator wrote" | `docs/strategy.md:176-185`, `docs/goals.md:71-76` (G6), `docs/goals.md:130-136` (non-goals) |
| Runtime preference: gVisor first, Kata + QEMU as the stronger fallback. Firecracker is ruled out (no shared filesystem). **Superseded 2026-12-08 by D10:** the objection assumed untrusted jobs read the shared tree, which step 2 removed | `docs/plan-container-runtimes.md:170-191` |
| The build runs as root in a **privileged init container**, then an unprivileged `copy` container publishes the image | `compose_api/simulation/build_k8s.py:7`, `:745-775` (`build_job` at `:682`) |
| The read-back runs the image's own Python **privileged** | `build_k8s.py:131-132` (`inspect_script`), `:852-854` (`reread_job` at `:795`) |
| Lock and inspect Jobs are unprivileged, scratch-only, with no service-account token, but they mount private-source credentials when an entry needs them | `build_k8s.py:247` (`_scratch_job`), `_credentials`; `lock_job` at `:370` |
| The job monitor already asks each backend about its own runs | `K8sPoller` at `build_k8s.py:983`; `hpc_tables.py:71` |
| `HpcRun.backend` is a free `String(16)` (`slurm`, `k8s`), so adding `sandbox` needs no enum migration | `compose_api/db/tables/hpc_tables.py:72` |
| The `submission` table has **no** backend column, so the worker always sbatches | `hpc_tables.py:108-130`; `simulation/submission_worker.py:318-342` |
| The curation ladder runs from `listed` to `curated`; HPC needs `tested` | `compose_api/registry/manifest.py:28`, `:46` |
| `RegistryEntry` already has a per-entry gate, `access_role` (private repos) | `manifest.py:122`, `:175-184` |
| Precedent for filtering entries per caller: `usable(manifest, roles)`. An environment needs the roles of all its members. A version keeps the roles recorded when it was made | `compose_api/registry/access.py` |
| On a tie, `entry_for_module` returns the **first** entry, so two entries with the same module root are ambiguous | `manifest.py:262-269` |
| biosim-toolkit: PyPI `0.1.0`, root `biosim_toolkit`, level `tested`, in `registry_env`. It has no compliance cases | `compose_api/registry/manifest.yaml:151-169`; `compose_api/registry/compliance/` |
| `local:!` (import anything) is always refused | `compose_api/registry/validation.py:145`; `validate_submission` at `:327` |
| Run endpoint, ownership stamping, and the validation call | `compose_api/api/routers/simulation.py:293`, `:344`, `:394` |
| Capabilities that `/auth/me` reports; the admin dependency; role settings refuse the default role | `compose_api/authorization.py:117`, `:67`; `compose_api/config.py:252-259` |
| Run labels need their key registered first | `compose_api/simulation/labels.py:12` (`LABEL_KEYS`) |
| Environment lifecycle | `compose_api/environments/lifecycle.py`: `build_version` `:38`, `start_compliance` `:64`, `resolve_and_build` `:73`, `mash_up_for` `:190` |
| Compliance case layout | `compose_api/registry/compliance/<entry>/<case>/` (`case.yaml`, `document.pbg`, `reference.csv`), e.g. `pbsim-common/copasi-phase-cycle` |
| CLI run command | `clients/python/compose_api_client/cli/commands.py:1025` (`@claims("run", "run-simulation")`) |
| Web UI submit flow | `webapp/app/pages/simulations/new.vue` (`VisibilityChoice` `:256`, review `:268`, Submit `:304`); query builder `webapp/app/composables/useSubmitRun.ts:32`; editor `webapp/app/pages/composites/new.vue`; admin pattern `webapp/app/components/EnvironmentAdmin.vue` |
| Deploys: code-only PRs deploy nothing. Changing `kustomize/base`, `kustomize/config/compose-api-rke` or the overlay outside a release PR fails `deploy-guard` | `CLAUDE.md` "Deploys are GitOps" |

## Facts checked 2026-12-08 for Firecracker (primary sources; links at the end)

| Fact | Source |
|---|---|
| Firecracker emulates six devices: virtio-net, virtio-balloon, virtio-block, virtio-vsock, a serial console, and a minimal keyboard controller. None shares a filesystem: no virtio-fs, no 9p | Firecracker FAQ |
| vsock joins guest `AF_VSOCK` sockets to `AF_UNIX` sockets on the host: the guest connects to CID 2 and a port, and the host listens on `<socket path>_<port>` | Firecracker `docs/vsock.md` |
| Block device hotplug is a developer preview only, needs PCI transport (`--enable-pci`), and the guest must rescan the PCI bus itself | Firecracker `docs/device-hotplug.md` (v1.16.1) |
| For arbitrary code from many tenants: one tenant per Firecracker process; start it with the `jailer`; a unique uid/gid per microVM; its own network namespace (`--netns`); cgroups and resource limits; the default (strictest) seccomp filters; SMT off; KSM off; swap off; ECC memory with TRR; host, guest and microcode patched; nested virtualization off on the host (`kvm_intel.nested=0`) | Firecracker `docs/prod-host-setup.md` |
| The jailer `pivot_root`s into a chroot, enters new mount and PID namespaces, drops to the given uid/gid, makes a per-VM cgroup, and sets resource limits | Firecracker `docs/jailer.md` |
| Firecracker uses KVM (`/dev/kvm`); the only exception is Nitro Sandboxes on EC2 | Firecracker FAQ |
| firecracker-containerd was archived on 2026-11-10 and is no longer maintained; its README points to Kata Containers | firecracker-containerd README |
| Kata does not support `volumeMount.subPath` (any hypervisor). Kata with Firecracker needs the devmapper snapshotter and a thin-pool on each node | Kata `Limitations.md`; Kata Firecracker how-to |
| Not in the repo: whether the RKE2 nodes are virtual machines. The cluster name `vxrails` suggests Dell VxRail, which is VMware-based (an inference). Option B needs separate bare-metal hosts either way | `CLAUDE.md` |

---

## Decisions

Step 0 decided nine of these on 2026-12-07 (the "Step 0 #" column). The rest belong to later steps and stay open
until that step starts.

| # | Step 0 # | Question | Decision or recommendation | Why | Status |
|---|---|---|---|---|---|
| D0 | 1 | Has strategy decision 3's trigger fired, or do we build ahead of it? | Was: build ahead of the trigger; code from outside the team stays out. **Proposed 2026-12-08:** the trigger is pulled for the sandbox tier only. Code from outside the team may run in the sandbox once steps 8 and 9 pass a security review; HPC is unchanged | Use case 3 is end-user code from many tenants | **Reopened 2026-12-08:** needs the owner of `docs/strategy.md` |
| D8 | 2 | Sandbox-only scope, with HPC unchanged? | **Yes.** Untrusted code never reaches SLURM or the privileged builder. HPC admission stays: registered entries at `tested` or higher | HPC's boundary is access control, not isolation (G6) | **Decided 2026-12-07** |
| D9 | 3 | Where do sandbox runs execute, given `CLAUDE.md` says "HPC is the only backend" and G7 wants one backend? | **On dedicated Firecracker hosts outside RKE2, dispatched by compose-api; a separate untrusted tier, not a second backend.** Same way in (`/simulation/run`), same run records. Still an explicit exception to G7 | Was "on the RKE cluster" (gVisor). D10 moves the VMs off the cluster, so an escape lands on a host with nothing of value | **Changed 2026-12-08** by D10 |
| D1 | 4 | "Untrusted": a new curation level, or a separate field? | **Separate field `trust: trusted \| untrusted`** | `level` measures how far an entry was checked; `trust` says whether its code came from our supply chain (`plan-container-runtimes.md` §4.3). An untrusted entry can reach `tested` in the sandbox and still stay off HPC. A lowest rung can't express that | **Decided 2026-12-07** |
| D10 | 5 | Which runtime, and how firmly? | **Firecracker microVMs on dedicated bare-metal hosts, each started through the `jailer` by a small host agent (option B).** Was: gVisor, with Kata + QEMU as the fallback | No filesystem sharing; one tenant per microVM; a run's VM can have no network device; an escape lands on a host holding no credentials, no store and no route into the cluster; Firecracker's production guide applies in full. Weighed and not chosen: gVisor (shares host files through its gofer), Kata + QEMU (virtio-fs), and option A, Kata + Firecracker in RKE2 (files over the pod network, an escape lands on a cluster node, jailer use unconfirmed). B's cost: we build and own the orchestration, since firecracker-containerd is archived | **Decided 2026-12-08** (you), replacing gVisor |
| D11 | 6 | What does promotion from untrusted to trusted require? | **A manifest PR with evidence and a named `reviewer`, then a fresh build through the trusted builder.** Sandbox-built images never run on HPC | Same process as raising a curation level. A fresh build means the image on HPC came from our own supply chain | **Decided 2026-12-07** |
| D4 | 7 | Who may run in the sandbox at first? | **A new admin-only `sandbox_role`** until step 9, which replaces it with access for end users, per-tenant quotas, and abuse limits | Keeps an admin in the loop (1a) until the hosts are proven | **Decided 2026-12-07; reopened 2026-12-08** for step 9 |
| D12 | 8 | How does use case 2's glue code relate to the G5 adapter registry? | **User glue code is sandbox-only and lives with its run. An adapter worth reusing goes into the registry by PR (steps 1–6), like any other entry** | G5 commits to a curated adapter registry this year. This keeps one path to "trusted" | **Decided 2026-12-07** |
| D13 | 9 | How do `goals.md` and the grant framing change? | Was: "not in production this year; the sandbox path is being built, switched off". **Proposed 2026-12-08:** untrusted end-user code is allowed in the sandbox tier once steps 8 and 9 pass a security review. Update the G6 row and tracker row `A3.4.oci` (`docs/grant/trd3/tracking/TRACKER.md:228`) | Follows from D0 | **Reopened 2026-12-08:** needs the strategy owner |
| D2 | | How do we copy biosim-toolkit? | **Fork it, rename the import root to `biosim_toolkit_sbx`, and install by `git` + a full `commit`.** The manifest validator must refuse two entries that claim the same module root, nested roots aside | Sharing the root `biosim_toolkit` makes `entry_for_module` ambiguous and could change what production HPC runs resolve to | **Open (step 1).** Proposed fork: rename the import root to `biosim_toolkit_sbx` and install by `git` + a full commit. A personal fork `NovrusShehaj/biosim-toolkit-sbx` at `d7fc89b` exists outside this branch and is not recorded here until this step is done |
| D3 | | A new endpoint, or a parameter on `run-simulation`? | Optional `execution=hpc\|sandbox` on `POST /simulation/run` | One way in (G7). Runs, datasets, events and the run page are reused. Additive, so pbest is unaffected | **Open (step 3)** |
| D5 | | How does glue code travel (use case 2)? | Modules under `glue/` in the submitted archive, addressed `local:glue.<module>.<Class>`, sandbox only | Keeps `local:!` refused everywhere. Glue can only come from the run's own archive | Open (step 7) |
| D6 | | Where do sandbox-built images go? | Was: a quarantine registry path, pushed by digest. **Proposed 2026-12-08:** a sandbox build's result is a raw root-filesystem image named by its sha256, kept in a quarantine store and booted read-only by later run VMs. Nothing is pushed to a registry from inside a VM | No registry credentials ever enter an untrusted VM, and no host unpacks untrusted image layers. Identity is still a digest (`plan-container-runtimes.md` §1) | Open (step 6) |
| D7 | | May a fake sandbox run outside tests? | Yes in `dev`/`test` namespaces, refused in `prod` | Lets the whole UI flow be shown locally before step 8 | **Open (step 2).** `Settings` must refuse `fake` with `namespace=prod` |
| D14 | | How do files cross the microVM boundary? | **As streams over vsock, carried by the host agent.** Inputs go in; results come back as one tar stream that compose-api reads in user space (regular files and directories only; no links, devices, absolute or `..` paths; size and file-count caps) and writes to the store. Nothing is mounted on a host | Rule 2: no shared filesystem, and no host kernel parses a guest-built filesystem | Proposed (steps 2b, 8) |
| D15 | | Which way does compose-api talk to the hosts? | **compose-api calls each host agent over mutual TLS; the agent answers on the same connection.** Hosts accept nothing else and hold no credentials for the cluster, the store or any registry | An escape on a host gains no way into the cluster. The worst it can do is lie about the runs on that host, and compose-api already treats everything from a sandbox as untrusted | Proposed (step 8) |
| D16 | | What network does a microVM get? | **Run VMs: none** (no virtio-net device). **Build VMs (step 6):** a device in their own network namespace, with egress only to the package mirrors through an allow-listing proxy on the host | Rule 3; builds must fetch packages | Proposed (steps 6, 8) |
| D17 | | Who provides and runs the hosts? | Bare-metal x86_64 hosts with KVM, outside RKE2 and in their own network segment, hardened per Firecracker's production guide, with a named owner for patching | SMT and side channels cannot be controlled from inside a virtual machine | **Open:** needs the cluster admins (step 8a) |
| D18 | | What is a tenant, and what limits apply? | Proposed: a tenant is the run's owner (`owner_sub`) at first, an organization later. Per-tenant caps on concurrent VMs and on VM-minutes per day. One VM per run, never reused | Fairness and abuse (mining, denial of service) between tenants | Open (step 9) |
| D19 | | What boots in the microVM? | A guest kernel we build and pin by sha256; our guest init on its own read-only drive (not the environment image); the environment's root filesystem read-only; scratch on its own size-capped drive | The guest init is ours, but once the run starts, everything inside the VM is treated as untrusted | Proposed (step 8c) |

---

## Step 0: Make and record the decisions (documentation only)

**Status: not started.** The recommendations below are the working proposal. None of them is recorded in `docs/`, and none of these items is done.

### Decisions to make (proposals from 2026-12-07)

- [ ] **1. Trigger (D0):** *(Reopened 2026-12-08.)* build ahead of strategy decision 3's trigger. The sandbox path ships switched off, and
      code from outside the team stays out until the trigger fires.
- [ ] **2. Scope (D8):** sandbox only. Untrusted code never reaches SLURM or the privileged builder. HPC admission is
      unchanged: registered entries at `tested` or higher.
- [ ] **3. Where sandbox runs execute (D9):** *(Changed 2026-12-08: dedicated Firecracker hosts.)* on the RKE Kubernetes cluster, as a separate untrusted tier with the
      same way in and the same run records. Recorded as an explicit exception to G7.
- [ ] **4. Trust vs level (D1):** a separate `trust: trusted | untrusted` field on registry entries.
- [ ] **5. Runtime (D10):** *(Superseded 2026-12-08: Firecracker, option B.)* gVisor, provisional, with Kata + QEMU as the fallback. It switches on a security review
      requiring a guest kernel, or on what the cluster admins will install. Connecting it is step 8.
- [ ] **6. Promotion (D11):** a manifest PR with evidence and a named `reviewer`, then a fresh build through the
      trusted builder. Sandbox-built images never run on HPC.
- [ ] **7. Who may use it (D4):** *(Reopened 2026-12-08 for step 9.)* a new admin-only `sandbox_role` at first.
- [ ] **8. Glue code vs the adapter registry (D12):** user glue code is sandbox-only and lives with its run. Reusable
      adapters go into the registry by PR (steps 1–6), feeding G5.
- [ ] **9. Goals and grant framing (D13):** *(Reopened 2026-12-08.)* the non-goal becomes "not in production this year; the sandbox path is
      being built, switched off". The G6 row and tracker row `A3.4.oci` point to this work.

### Recording them (open)

- [ ] Add a dated decision to `docs/strategy.md` next to decision 3, covering decisions 1–7. Point section 8 ("What
      this document does not decide", `:418`, "The untrusted runtime. Parked…") at it.
- [ ] Update `docs/goals.md`:
  - The G6 row (`:101`).
  - The "Executing arbitrary user-supplied code" non-goal (`:134-136`), per decision 9.
  - A note under G7 (`:78`) for decision 3.
  - A note under G5 (`:64`) for decision 8.
- [ ] Update tracker row `A3.4.oci` in `docs/grant/trd3/tracking/TRACKER.md:228`.
- [ ] Record the decisions in `docs/strategy.md`, `docs/goals.md`, and the tracker (the items above). This plan's
      text is `docs/plan-sandbox-execution.md`; `.agents/SANDBOX_EXECUTION_PLAN.md` is the local copy. That copy does
      not by itself record the decisions.

### Reopened 2026-12-08 (Firecracker and end users)

- [ ] **D10:** Firecracker on dedicated hosts (option B), decided 2026-12-08.
- [ ] **D0, D4, D9, D13:** re-decide with the owner of `docs/strategy.md`, for end-user code from many tenants.
      Until then the sandbox stays admin-only (D4) and switched off in production.
- [ ] **D17:** ask the cluster admins for bare-metal KVM hosts, and name who patches them.
- [ ] Rewrite `docs/plan-container-runtimes.md` §4.2 and §5. Its objection to Firecracker ("every one of our jobs
      reads and writes the shared namespace tree") no longer holds for untrusted code, which step 2 confines to
      scratch; add the multi-tenant requirement. The recording items above then describe Firecracker, not gVisor.

**Gate:** not met. The decisions are recorded in `docs/`, or signed off in writing from whoever owns
`docs/strategy.md` (past decisions there name the person who confirmed them). Step 1 doesn't wait on this gate; the
docs PR can land alongside it.

## Step 1: Use case 1a, the untrusted flag in the registry

**Status: not started.** No API shape change in this step. `execution` is an argument of `validate_submission` /
`check_address` / `find_violations` only; `POST /simulation/run` has no such parameter and always validates as HPC.
Every existing entry keeps the default `trusted`.

**Changes**
- [ ] `manifest.py` `RegistryEntry`: `trust: Literal["trusted", "untrusted"] = "trusted"`.
- [ ] `Manifest._trust_boundaries`:
  - An untrusted entry may not list a bundle whose environment is `shared` or `prebuilt` (`registry_env`,
    `viva-pde-particle`, `viva-biogears`). The kinds come from `environments.yaml`. The import of
    `load_environments` sits inside the validator because `environments.py` imports this module.
  - No two entries may claim the same module root. A nested root (`pkg` and `pkg.sub`) is still allowed; the longer
    one wins. The shipped manifest (66 entries, catalog included) has no shared root, so the check is not narrowed
    to pairs whose `trust` differs.
- [ ] New `compose_api/registry/trust.py`:
  - `is_untrusted(entry)`.
  - `environment_trust(spec, manifest)`: untrusted when any member (`members_of`) is.
  - `version_trust(version)`: reads `spec["trust"]` on an `EnvironmentVersion` or a spec mapping. Missing or
    `trusted` means trusted (versions made before the field). Any other recorded value is untrusted. It does not
    read the manifest, so a later edit cannot change it. Nothing writes the field yet; that is step 6.
- [ ] `validation.py`: `execution: Literal["hpc", "sandbox"] = "hpc"` on `validate_submission`, `check_address` and
      `find_violations`. `_trust_reason` refuses HPC with `` `<id>` is untrusted: it runs only in the sandbox ``,
      and that violation is `always_rejected`, so `address_policy=warn` cannot let it through. Sandbox validation
      skips the HPC level and bundle gates for an untrusted entry and still applies a version's standing. `local:!`
      and non-`local` protocols stay refused for both. A trusted entry below `tested` is still refused in the sandbox.
- [ ] `lifecycle.composable` reports the same trust sentence, ahead of the install and level checks.
      `mash_up_for` raises `MashUpError(409, ...)` from that sentence before it touches the database.
- [ ] `docs/registry-onboarding.md`: "Untrusted entries" describes the pull-request constraints.

**Audit requirements (not done).** Close these gaps in the manifest and cover each with a test.
The rules are the ones `access.problems` already applies to private entries.
- [ ] An untrusted entry that `registry_env` lists in `environments.yaml` was accepted when its own `bundles` were
      empty. `_trust_boundaries` must check `members_of(spec)` as well as `bundles`.
- [ ] A trusted entry could `requires` an untrusted one, which `with_requirements` would then carry into its
      environments. Refused; an untrusted entry may still require trusted ones.
- [ ] An untrusted entry could be `kind: core`, which every composed environment provides. Refused.
- [ ] An untrusted root could nest with another entry's (`pkg` / `pkg.sub`), so a module would belong to one entry
      and its package to the other. Refused when either side is untrusted; trusted–trusted nesting still loads.
- [ ] `version_trust(version, manifest)` must also take the manifest. It reads the recorded value (a later edit
      cannot promote) **or** any listed entry that is untrusted now (a demotion takes effect at once), like
      `access.version_roles`. Before, demoting an entry would have left its existing versions trusted.
- [ ] `test_mash_up_for_refuses_an_untrusted_entry_before_the_database` asserted `database.assert_not_called()`,
      which passes even after `database.get_environments_db()` is called. It must assert `database.mock_calls == []`.
- [ ] The refusal sentence is made in one place (`trust.untrusted_reason`, `is_trust_refusal`). `check_address`'s
      `always_rejected` and `mash_up_for` must not match a copied string literal.
- [ ] The shared-root check is its own validator. The trust validator returns before reading `environments.yaml`
      when no entry is untrusted (that read cost ~1 ms × 3 per `load_manifest` call).
- [ ] `docs/registry-onboarding.md` separates what the manifest enforces from what review checks.

**The biosim-toolkit copy (D2)**
- [ ] Fork `biosimulations/biosim-toolkit` as `NovrusShehaj/biosim-toolkit-sbx` (default branch only). One commit
      on `0.1.0` (`553e1f9`): **`d7fc89bb3476b116d2a3f4baded98f29e84ab4f5`**, pushed as `main`.
  - Import root `biosim_toolkit` → `biosim_toolkit_sbx`; distribution `biosim-toolkit` → `biosim-toolkit-sbx`, so
    the two never install the same distribution in one environment.
  - The PyPI `release.yml` workflow is removed, so the copy is never published.
  - The end-to-end test rewrites the fixtures' `local:biosim_toolkit.` addresses to the copy's root.
  - Its own suite must pass: ruff, and the COPASI and Tellurium end-to-end runs. A clean install from the public
    URL at the commit must work. The original `biosim_toolkit` must not be importable from that copy.
- [ ] `manifest.yaml` entry `biosim-toolkit-untrusted`, right after `biosim-toolkit`: `trust: untrusted`,
      `level: listed`, no `bundles`, `install: {git: …/biosim-toolkit-sbx, commit: d7fc89b…}`, `module_roots:
      [biosim_toolkit_sbx]`, and evidence. It must load with the real manifest, with no composition problems;
      `biosim_toolkit_sbx.*` resolves to it and `biosim_toolkit.*` still to the trusted entry.
- [ ] Replace `test_shipped_entries_are_trusted` with `test_only_the_sandbox_copy_is_untrusted`: a deliberate tripwire,
      so the next untrusted entry is a conscious edit.

**Tests** (`tests/registry/test_trust.py`, new; extend `tests/api/test_submission_rejection.py`)
- [ ] Untrusted entry + `execution=hpc` → 400 naming the trust reason. The HTTP test posts a class of the
      shipped `biosim-toolkit-untrusted`, not a monkeypatched synthetic entry with the same id.
- [ ] Untrusted entry + `execution=sandbox` → passes validation.
- [ ] An untrusted entry listed in `registry_env` (and in `viva-pde-particle`) → the manifest fails to load.
- [ ] A shared module root → the manifest fails to load.
- [ ] `mash_up_for` with an untrusted entry for an HPC run → 409, and the database is not called.
- [ ] Audit additions: `registry_env`'s `entries` list; trusted requires untrusted; untrusted core; nested roots
      (both directions, and trusted–trusted still loads); version promotion refused, demotion at once.
- [ ] Mutation check: breaking each new rule (requires, `members_of`, touching the database first, the demotion
      branch) makes its test fail.

**Gate:** not met. `make check` and `make test` pass. A simulation job asks for `--mem=8GB` (`job_script.py`), so the
SLURM Docker VM needs at least 10 GB or the two memory tests cannot be scheduled. That is not a reason to skip them
on a machine that has the memory.

## Step 2: The sandbox seam (no sandbox attached)

**Status: not started.** Production stays on `sandbox_backend="none"`. Nothing sets `submission.backend` to
`sandbox` until step 3, and the worker only leaves the SLURM path when a row already says `sandbox`.

**Revised 2026-12-08 (Firecracker).** Build the executor seam (`SandboxExecutor`, `SandboxRun` and its contract),
`UnconfiguredSandbox`, `FakeSandbox`, the worker branch, the poller, the migration, and `sandbox_role`. Step 2b
replaces the Kubernetes pieces this step would otherwise add: `k8s_spec.py` with its tests, and the `k8s` backend
value with `sandbox_runtime_class`. The `publish` rules (caps, regular files only, no links) become compose-api's
results reader, and the trusted job record (step 8's note) is written by compose-api.

**Audit (before the code).** The plan's two-container split cannot carry the input. Init containers run before the
main container, and the untrusted container must not mount the shared claim, so nothing in the original sketch
could put the submitted files into scratch. A trusted `stage` init does that, read-only on the claim, and then
`run` sees scratch alone. `k8s` is a legal setting once a runtime class is set, but step 8 has not connected an
executor: startup raises rather than installing `UnconfiguredSandbox` and looking configured. `fake` is refused
when `namespace` is `prod` at `Settings` construction (the same moment as the role checks; `override_settings`
does not re-validate, which is already true of `admin_role`).

**Changes**
- [ ] `compose_api/sandbox/executor.py`: `SandboxExecutor` with `submit`, `status`, `cancel`, and `build`.
      `submit` takes a `SandboxRun` and returns the external id. `build` returns an `ImageRef` (digest only).
- [ ] `compose_api/sandbox/unconfigured.py`: `UnconfiguredSandbox` raises `SandboxNotConfiguredError` on every call.
      The message is the step 3 sentence, "sandbox execution is not configured on this service".
- [ ] `tests/fixtures/sandbox.py`: `FakeSandbox` writes `output/result.txt`, `results.zip`, and `events/job.jsonl`,
      and appends every call to `calls`. The `fake_sandbox` fixture saves, sets, yields, and restores the global
      executor. Both are re-exported from `tests/conftest.py`.
- [ ] `config.py`: `sandbox_backend` (`none` / `fake` / `k8s`, default `none`), `sandbox_runtime_class`,
      `sandbox_role`. `sandbox_role` is on the not-the-default-role list. `fake` is refused when `namespace` is
      `prod`. `k8s` requires a non-blank runtime class.
- [ ] `dependencies.py`: `global_sandbox_executor` with `get_*` / `set_*` / `get_required_*`. `init_standalone`
      builds it from settings (`factory.sandbox_executor`) and registers `SandboxPoller` only when the backend is
      not `none`. Shutdown clears it. `k8s` raises at startup: no executor applies a Job yet.
- [ ] `compose_api/sandbox/k8s_spec.py`: `run_job` returns a `V1Job` and does not apply it.
  - `stage` init (trusted, service user): copies the staged inputs (`SandboxJobRequest.inputs`) into the experiment
    directory and into scratch. (Was: scan the experiment directory, read-only; see the second audit.)
  - `run` init (untrusted): `privileged=False`, `allow_privilege_escalation=False`, `run_as_non_root` as uid 65534,
    drop all capabilities, seccomp `RuntimeDefault`. Limits are 2 CPU / 8Gi, or 1 CPU / 1Gi for batch (requests
    equal limits). The only mount is the `emptyDir` scratch volume.
  - Pod: `runtime_class_name`, `automount_service_account_token=False`, `active_deadline_seconds`, label
    `compose-api/sandbox: "true"` on the Job and the pod. No secret volume and no host path.
  - `publish` main container (trusted, service user, unprivileged): copies `output/`, `events/`, and `results.zip`
    back onto the claim, refusing a copy over 1 GiB, 64 MiB, and 1 GiB, or one holding a symlink or other special
    file. The runner command inside `run` is a deliberate stop until step 8; this value is never applied while the
    backend is `none` or `fake`.
- [ ] Alembic `b7c1e9a4d582`: `submission.backend VARCHAR(16) NOT NULL DEFAULT 'slurm'`, `ADD COLUMN IF NOT EXISTS`.
      `ORMSubmission.backend` matches. `tests/common/test_migrations.py` head is that revision, and `submission`
      is in the column set a fresh database and an upgraded one must share.
- [ ] `Submission.backend` defaults to `slurm`. `complete_submission` takes `backend` and `external_id`;
      `slurmjobid` may be `None`. The worker, when `backend == "sandbox"`, skips `ensure_image` and sbatch, calls
      `executor.submit`, and records the run with `backend="sandbox"`. No executor, or `UnconfiguredSandbox`,
      fails the run permanently and does not call `submit_simulation_job`.
- [ ] `compose_api/sandbox/poller.py`: `SandboxPoller.states` asks the executor and returns `SlurmJob`s the way
      `K8sPoller` does. The monitor's existing loop calls it only for runs whose backend is `sandbox`.

**Requirements from review (not done).** Production stays on `none`, so the sandbox branch is never reached until a
later step turns it on. These have to hold:
- [ ] **The input never reached the sandbox, and was deleted.** `SandboxRun` carried no input. The worker removed the
      staging right after `submit`, and the spec's `stage` copied from the experiment directory, which only SLURM's
      path fills (`cp` over SSH before sbatch). `SandboxRun.inputs` must hold the staged files, and the
      `SandboxExecutor` docstring states the contract: `submit` returns only once the run has its own copy in
      `experiment_dir` (the worker then removes the staging, as after sbatch), and it is idempotent per
      `experiment_id` (a worker that lost its lease submits again). Staging the API cannot see is a permanent
      failure. `stage` copies the named inputs into the experiment directory and scratch, so its claim mount is
      read-write (it is trusted and runs before the untrusted container).
- [ ] **`publish` copied symlinks onto the claim.** `cp -a` keeps links, and `/results` serves
      `<experiment>/results.zip` without resolving it, so a run that left `results.zip -> ../<other>/results.zip`
      would have served another run's private results. `publish` must refuse anything but regular files and
      directories (`find ! -type f ! -type d`), and copies with `cp -R`.
- [ ] **The fake's events were all dropped.** They carried the correlation id as `trace_id`, and the ingester skips
      a line whose trace is not `trace_id_from_correlation(...)`. The fake must write the job script's events: the
      derived trace and job span, `job.start`/`job.end`, and `artifact.written` for the input, `output/result.txt`
      and `results.zip`. So "the data service and `EventIngester` work unchanged" has to be tested, not assumed.
- [ ] **A failed sandbox run was recorded as `slurm`.** `_end_unsubmitted` used the column default, and the test
      asserted it. It must copy `submission.backend`.
- [ ] Smaller: the poller must not give `suspended`/`unknown` an end time (only `builds.FINISHED` does); paths in the stage
      and publish scripts are quoted; the pod sets `enable_service_links=False`, so the untrusted container gets no
      `*_SERVICE_HOST` variables naming the namespace's services; the fake answers `FAILED` for a job it no longer
      has, as `K8sPoller` answers a missing Job; the unconfigured test restores the previous executor.

**Tests**
- [ ] `tests/sandbox/test_k8s_spec.py`: unprivileged run container; scratch is its only mount; no credentials or
      host path; runtime class, no service-account token, no service links, deadline, and label; both limit sizes;
      publish caps. Second audit: the stage and publish scripts run in bash. Stage copies each input (a path with a
      space) to both places; publish copies the three results, and refuses a planted symlink (`results.zip`, a file
      in `output/`, `output` itself) and a copy over its cap.
- [ ] `tests/common/test_migrations.py` passes with the worker tests.
- [ ] `tests/sandbox/test_worker.py`: a `sandbox` row calls `FakeSandbox.submit`, writes the three files, records
      `backend="sandbox"`, and never calls `submit_simulation_job`. An unconfigured executor fails the row and
      still does not call it. Second audit: the SLURM service is an autospec spy (`mock_calls == []`, every method)
      and `ensure_image` a spy; the input lands in the experiment directory and the staging is removed; the
      `EventIngester` stores every line the fake wrote and registers the input, `output/result.txt` and
      `results.zip`; a failed run is recorded as `sandbox`; staging the API cannot see fails without calling the
      executor.
- [ ] Second-audit mutation check: the fake's old trace id, no symlink check, the failed run's old backend, a fake
      that ignores `inputs`, no sandbox branch in the worker, and service links on each make a test fail.
- [ ] `tests/sandbox/test_settings.py`: `fake` refused in `prod`; `k8s` without a runtime class refused; `k8s`
      with `gvisor` accepted; `sandbox_role="user"` refused; defaults stay off; `UnconfiguredSandbox` raises on
      every method.

**Gate:** not met. `make check` and `make test` pass. Production stays on `none`. CLI table snapshots need a wide
terminal (`COLUMNS=200`); a narrow one clips Rich headers and is not a failure of this step.

## Step 2b: Re-shape the seam for Firecracker (no host attached)

**Status: not started.** Code only; production stays on `none`. Later steps go through the executor seam and do not
depend on the Kubernetes Job spec this step removes.

**Changes**
- [ ] `config.py`: `sandbox_backend` becomes `none` / `fake` / `firecracker` (drop `k8s`); drop
      `sandbox_runtime_class`. Add `sandbox_agents` (each host agent's `https://` URL), `sandbox_agent_ca` (the CA
      that signs agent certificates), and the client certificate and key paths, which come from `SECRET_ENV_FILE`.
      `firecracker` needs at least one agent and the CA. Startup still refuses `firecracker` until step 8 connects
      an executor.
- [ ] `compose_api/sandbox/vm_spec.py` replaces `k8s_spec.py`: a pure function from a `SandboxRun` to the request a
      host agent receives. vCPUs and memory follow the SLURM sizes (2 / 8 GiB, or 1 / 1 GiB for batch); the root
      filesystem and the kernel are named by sha256; the root filesystem and the guest-init drive are read-only;
      scratch has a size cap; there is **no network interface**; there is one vsock device; the deadline comes from
      `time_limit_minutes`. Nothing here starts a VM.
- [ ] `compose_api/sandbox/results.py`: reads a results tar stream into the experiment directory. It accepts regular
      files and directories only (no symlinks, hard links, devices or FIFOs), refuses absolute and `..` paths, and
      caps `output/` at 1 GiB, `events/` at 64 MiB, `results.zip` at 1 GiB, and the number of files. It writes into a
      temporary directory and moves the result into place, so a refused stream leaves nothing behind. This is step
      2's `publish` in Python. The filter is our own: `tarfile`'s `data` filter still allows links that stay inside
      the destination.
- [ ] The trusted job record: compose-api writes a sandbox run's `events/job.jsonl` (start, end, and the artifact
      manifest of what `results.py` accepted). Only `events/engine.jsonl` comes from the guest.
- [ ] Remove `k8s_spec.py` and `tests/sandbox/test_k8s_spec.py`. `factory.py`, `sandbox/__init__.py` and the
      config comment say Firecracker.
- [ ] Check before step 8: `staging.py` leaves the experiment directory to the SLURM service user. Either
      compose-api may create and write a sandbox run's experiment directory, or the writer runs as that user.

**Tests**
- [ ] `tests/sandbox/test_vm_spec.py`: a run has no network interface; the root filesystem and guest-init drives are
      read-only; scratch is capped; both sizes; the deadline; image and kernel named by sha256 only.
- [ ] `tests/sandbox/test_results.py`: a normal stream lands. Each of these is refused and leaves nothing written: a
      symlink, a hard link, a device, a FIFO, an absolute path, a `..` path, a file over its cap, too many files, a
      truncated stream.
- [ ] `tests/sandbox/test_settings.py`: `firecracker` without agents or the CA is refused; `k8s` is no longer
      accepted.
- [ ] The step 2–5 tests on `FakeSandbox` pass unchanged.

**Gate:** `make check` and `make test` pass. Production stays on `none`.

## Step 3: Use case 1d API, `execution=sandbox` on `run-simulation`

**Status: not started.** `execution` defaults to `hpc`, so existing clients stay unchanged. A sandbox run needs a
trusted environment that already exists (`registry_env` in the tests). `biosim-toolkit-untrusted` is in no
environment, so use case 1d with that entry waits for step 6.

**Audit.** The 401, 403 and 409 return before the upload is staged and before any simulation row. A missing
`environment` is a 400, also before a row, and only after the caller and the executor have been accepted: an
unconfigured sandbox is a 409 even when the environment is omitted. `sandbox:run` is the UI switch (role and
`sandbox_backend != "none"`). The route's 403 is the role alone, so a caller who holds the role while the executor
is `UnconfiguredSandbox` gets the 409 the plan names. Cancellation of a sandbox run is taken before the "no SLURM
job" branch, because that run's `slurmjobid` is null.

**Changes**
- [ ] `Execution(StrEnum)`: `HPC = "hpc"`, `SANDBOX = "sandbox"`.
- [ ] `submit_simulation` takes `execution: Execution = Execution.HPC`.
  - Anonymous → 401. Signed in without `sandbox_role` → 403.
  - `UnconfiguredSandbox` or no executor → 409 `"sandbox execution is not configured on this service"`, before
    staging.
  - Then the environment is required (`a sandbox run names its environment`). Inference stays on the HPC path.
  - `validate_submission(..., execution=execution.value)`.
  - Label `executor=sandbox` (`LABEL_KEYS` gains `executor` first). HPC runs do not get the label.
  - `run_simulation(..., backend="sandbox")` writes that on the submission row.
- [ ] `CAPABILITIES["sandbox:run"]` is `may_run_sandbox`: the role and `sandbox_backend != "none"`.
- [ ] `make clients` regenerated the spec, the Python client, and `webapp/app/api/schema.d.ts`. The hand-written
      `ComposeSession.submit` takes `execution` and passes it through. pbest is untouched; the parameter is optional.
- [ ] CLI `run --sandbox` sets `execution=sandbox`. `@claims("run", "run-simulation")` is unchanged. `make cli-docs`
      added the flag to `docs/cli.md`.
- [ ] `cancel_simulation`: a run with `backend="sandbox"` calls `executor.cancel(external_id)` and does not call
      `cancel_simulation_job`. A run still `submitting` says "the sandbox" rather than SLURM.

**Tests** (`tests/api/test_sandbox_submission.py`, plus `tests/client/test_cli.py`)
- [ ] Backend `none` → 409, and the simulation and submission counts are unchanged.
- [ ] Cancel → `FakeSandbox.cancel` with that run's external id; the SLURM autospec's `mock_calls` is empty.
- [ ] Anonymous → 401. Signed in without the role → 403.
- [ ] `FakeSandbox`: the worker submits, the poller marks the run `completed`, `/results/simulation/results/file`
      returns the zip (`result.txt` inside), `GET /simulations/{id}` has `labels.executor == "sandbox"`, and the
      SLURM spy is untouched.
- [ ] `execution=hpc` with `local:!` is still a 400 whose violation is `always_rejected`.
- [ ] A sandbox run that names no environment → 400, no rows, and the executor is not called.
- [ ] `/auth/me` includes `sandbox:run` only when the role is set, the caller holds it, and the backend is not
      `none`.

**Requirements from review (not done).** 401, 403 and 409 come before the upload is staged; nothing in the request
builds an image (a named environment resolves to an existing version through `version_for`); and no other route
records a run (`run_simulation`'s other callers are compliance, SED-ML and curated runs, all `slurm`), so a run
validated for the sandbox cannot reach SLURM another way. These also have to hold:
- [ ] **The executor was never told what to run.** Step 3 makes the caller name an environment, but `SandboxRun`
      carried only `batch` and the inputs: not the environment version, the end time, or the time limit, all of
      which the SLURM path hands its job script. A step 8 executor could not pick the image or the Job's deadline.
      `SandboxRun` must have `simulator_id` (the version named), `end_time`, and `time_limit_minutes` (defaulted from
      `slurm_time_limit_minutes`, as SLURM's is). The fake's input dataset must carry the job script's attributes
      (`file_type`, `end_time`, `batch`).
- [ ] **Nothing tested that the route validates as the execution it was given.** Every test named a trusted COPASI
      class, so `validate_submission(..., execution="hpc")` for every run would have passed them all. A new test
      posts `biosim-toolkit-untrusted`'s class: 400 with the always-rejected trust reason for HPC, and a queued run
      with `submission.backend = 'sandbox'` for the sandbox.
- [ ] Smaller: the 409 test restored the executor to `None` rather than what was there before.
- [ ] Mutation check: validating every run as HPC; telling the executor version 0, end time 1.0, or a 1-minute limit;
      the fake's input attributes wrong. Each makes a test fail.

Left open (do not treat these as done):
- The route answers 500 "Simulation service is not initialized" for a sandbox run when the SLURM service object is
  missing, though a sandbox run never uses it. Production always has it.
- The worker's retry message says "did not reach SLURM within ... s" for a sandbox row too.
- The CLI's `--sandbox` does not check `--environment` itself; the API's 400 says what is missing.

**Gate:** not met. `make check` (including `make check-clients`) and `make test` pass. Production stays on `none`.

## Step 4: Use case 1d UI, the "Run in sandbox" button

**Status: not started.** The button has to work for a signed-in caller holding `sandbox:run`. That needs a real
Auth0 sign-in; the web app has no other way to a signed-in state, and there are no component-mount tests.

**Audit.**
- `simulations/new.vue` offers three modes (`archive`, `copasi`, `tellurium`). Curated runs go to `/curated/*` and
  do not accept `execution=sandbox`, so `ExecutionChoice`, `Runs in`, and `Submit to sandbox` apply only in `archive`
  mode, and switching mode away from `archive` resets `execution` to `hpc`.
- In `simulations/new.vue`, `AnySelect` always renders an `Automatic` item that clears `environment` to `undefined`.
  When Sandbox is chosen, the field switches to `USelect` (`required`) so `Automatic` cannot be picked; both `Next`
  and `Submit to sandbox` stay disabled until an environment is selected, and switching back to `HPC` clears an
  untrusted selection.
- Following `useMaxIntervalTime`, UI capability checks (`effectiveCapabilities`) drop capabilities when signed out or
  after a bearer token is rejected (`401`), so a stale `principal` never keeps `ExecutionChoice` or admin sections
  visible; `ExecutionChoice` also resets its model to `hpc` whenever it hides.
- `EnvironmentSummary.trust` combines manifest member trust with the default version's recorded `version_trust` for
  mash-ups, so a mash-up whose version was built untrusted stays `untrusted` even if the entry is later edited.
  `environments/[name]/index.vue` suppresses the privileged `Build` button when `isUntrusted(summary)`.
- `RunLabels.vue` turns `executor=sandbox` into a `Ran in sandbox` badge while keeping its `/simulations?label=executor:sandbox`
  filter link (avoiding duplicate badges on the overview card), and `simulations/[id].vue` shows `Sandbox job` with
  `run.external_id` instead of `SLURM job`.

**Changes**
- [ ] `webapp/app/components/ExecutionChoice.vue`, modeled on `VisibilityChoice.vue`: "HPC (default) / Sandbox",
      rendered only when effective capabilities include `sandbox:run`.
- [ ] `useSubmitRun.ts`: `RunOptions.execution`, passed through `runQuery`.
- [ ] Choosing Sandbox makes the environment picker required on `simulations/new.vue` and disables `Next` and
      `Submit to sandbox` until an environment is chosen.
- [ ] `simulations/new.vue`:
  - `ExecutionChoice` next to `VisibilityChoice` (in `archive` mode).
  - `Runs in` row in the review step when `sandbox:run` is held.
  - Submit button reads `Submit to sandbox` when Sandbox is chosen.
- [ ] `composites/new.vue`:
  - `ExecutionChoice` next to `VisibilityChoice`.
  - Untrusted environments listed only when Sandbox is chosen; switching back to HPC falls back to a trusted one and
    refreshes the language server manifest. Run button reads `Run in sandbox` when Sandbox is chosen.
  - `EnvironmentSummary` gains `trust` (`summarize`, `summarize_mash_up`, `registry.py`); `make clients`
    regenerates OpenAPI, `compose_api_client`, and `webapp/app/api/schema.d.ts`.
- [ ] `CatalogEntry` gains `trust`, `make clients` updates `schema.d.ts`, and `catalog.vue` renders an `Untrusted`
      badge on `biosim-toolkit-untrusted`.
- [ ] Run page (`simulations/[id].vue` and `simulations/index.vue` via `RunLabels.vue`): `Ran in sandbox` badge from
      `executor=sandbox`, plus `Sandbox job` in the overview details.
- [ ] Environment pages (`environments/index.vue`, `environments/[name]/index.vue`, `EnvironmentSandbox.vue`):
      `untrusted · sandbox only` badge on untrusted environments, and a `Sandbox` admin section (`environments:admin`)
      with disabled `Build in sandbox` (step 6) and `Run tests in sandbox` (step 5) buttons and reasons.
- [ ] Pure helpers in `webapp/app/utils/execution.ts`.

**Tests & verification**
- [ ] `webapp/test/execution.test.ts`: capability gating, rejected tokens, environment filtering per execution,
      required-environment rule, `runQuery` / `submittedExecution`, labels, and untrusted admin visibility.
- [ ] `make check` and `make webapp-check` pass (`eslint`, `nuxt typecheck`, `vitest`, `nuxt generate`).
- [ ] Backend tests: `tests/registry/test_environments.py` checks `EnvironmentSummary.trust`, `CatalogEntry.trust`,
      and recorded mash-up trust on `/registry/environments` and `/registry/entries`. `make test` passes.
- [ ] Shown locally against `make run` with `sandbox_backend=fake` and the role set; screenshots go in the PR.
      Sign in, submit a `.pbg` with Sandbox and `registry_env`, and see the run reach `Completed` with the
      `Ran in sandbox` badge.

**Gate:** not met. The button works end to end on `FakeSandbox` locally. It is hidden in production, where the
backend is `none`.

**Still to show.** A signed-in caller choosing Sandbox, the environment picker becoming required, Next and
`Submit to sandbox` staying disabled until one is chosen, the request carrying `execution=sandbox`, the composite
editor's `Run in sandbox`, and `EnvironmentSandbox` for an `environments:admin` caller. `make run` with
`SANDBOX_BACKEND=fake` and `SANDBOX_ROLE=<role>` in the dev env file, an Auth0 user holding that role, and
`make webapp-dev`. Those screenshots go in the PR.

Noted, and still open (each matters once untrusted environments exist, step 6):
- A study's Re-run link carries the environment, version and interval but not the execution, so re-running a
  sandbox run opens as HPC. Safe: HPC validation still refuses untrusted classes.
- `composites/new.vue` chooses Sandbox for an untrusted starting environment only if `/auth/me` has answered by the
  time the editor mounts; otherwise it falls back to a trusted environment.
- Hiding `Build` on an untrusted environment's page is cosmetic. `POST /registry/environments/{name}/build` has no
  trust guard until step 6, as that step plans.

## Step 5: Use case 1c, test the untrusted environment in the sandbox

**Status: not started.** It goes through the executor seam, so the switch to Firecracker does not change this step.

**Changes**
- [ ] Supply cases in `compose_api/registry/compliance/biosim-toolkit-untrusted/<case>/` (`case.yaml`,
      `document.pbg`, `reference.csv`), following `pbsim-common/copasi-phase-cycle`. A translated SED-ML
      time-course on its steps is a natural first case; biosim-toolkit's own CI does the same. process-bigraph-lang
      writes `local:biosim_toolkit.sedml.*`; the case's document must say `local:biosim_toolkit_sbx.sedml.*`, as
      the copy's own end-to-end test rewrites them.
- [ ] **Audit note:** cases run against a *version*, and an untrusted version first exists in step 6. On
      `FakeSandbox` step 5 can use a recorded fake version; the real thing needs step 6.
- [ ] `lifecycle.start_compliance` (`:64`): a version whose recorded trust is untrusted submits its cases with
      `execution=SANDBOX`. These are service-owned, public runs.
- [ ] `run-environment-version-compliance` is refused with 409 for an untrusted version while the sandbox is not
      configured. It must never fall back to SLURM.
- [ ] Results feed `compliance_runs.report` and `admission.standing_of` without changes.
- [ ] Later (note only): a case of `kind: command` that runs the package's own pytest suite in the sandbox.

**Tests**
- [ ] On `FakeSandbox`: cases run, the report shows them, and SLURM is never called.
- [ ] Unconfigured → 409, with no runs recorded.

**Gate:** `GET .../compliance` shows the untrusted version's cases run in the sandbox (in tests).

## Step 6: Use case 1b, build the untrusted environment in the sandbox

**Changes**
- [ ] Add guards. An environment whose trust is untrusted never reaches:
  - `build_k8s.build_job` (`:682`)
  - `lock_job` (`:370`), because pixi may run sdist build backends while locking
  - `reread_job` (`:795`)
  - the SLURM `build_container`

  The guarded entry points are `lifecycle.build_version` (`:38`), `resolve_and_build` (`:73`), `mash_up_for`
  (`:190`), `POST /registry/environments/{name}/build` and `create-environment-version`. Each goes through
  `SandboxExecutor.build` or answers 409. (Line numbers are as of `2d7b847`.)
- [ ] `SandboxExecutor.build` runs lock, build and read-back in one **build microVM**. Its network is D16's: egress
      only to the package mirrors, through the host's allow-listing proxy. The VM writes its result as raw bytes to
      an output drive: a root filesystem image, plus the read-back's interface manifest. The agent streams both
      back over vsock. compose-api stores the image by sha256 in the quarantine store (D6) without mounting or
      unpacking it; later run VMs boot from it read-only. No registry credentials enter the VM.
- [ ] The read-back (`describe` over the module roots) runs in that build VM, replacing the privileged
      `inspect_script`. Its JSON is untrusted: it is size-capped and checked against the `pbg-interfaces/1` shape
      before it is stored.
- [ ] Record `trust` on the version spec when it is created, in `ComposedSpec.as_json` (`environments/pixi.py:95`),
      as it already records `access_role`. Promotion then means a **fresh build through the trusted builder** after
      the manifest PR flips `trust`; a sandbox-built image is never reused on HPC (D11).
- [ ] Every guard asks `version_trust(version, load_manifest())` (step 1's signature): the recorded value, or any
      listed entry untrusted now, so a demotion stops HPC use at once.
- [ ] `FakeSandbox.build` returns a fixed fake sha256 and a canned interface manifest.
- [ ] Once this lands, lift step 3's "explicit environment only" limit: inference may make an untrusted mash-up for
      a sandbox run.

**Tests**
- [ ] For every guarded entry point, spies on `build_job`, `lock_job`, `reread_job` and the SLURM build assert
      **zero calls** for an untrusted environment, both unconfigured (409) and with `FakeSandbox`.
- [ ] The build's image is stored as an opaque blob by sha256; nothing opens it as a filesystem.
- [ ] An oversized or malformed interface manifest from a build is refused.
- [ ] The version stays untrusted after a manifest edit sets the entry's `trust` to `trusted`.

**Gate:** in tests, an untrusted environment can be created, built (fake), read back, tested (step 5) and run
(step 3) without touching the privileged builder.

## Step 7: Use case 2, custom glue code and adapters

With use case 3 this becomes the main way end-user code arrives. Addresses are still checked, but the microVM is the
boundary, not the check.

**Changes**
- [ ] Archive convention: glue modules at `glue/<module>.py` inside the submitted `.omex` or bundle, addressed
      `local:glue.<module>.<Class>`.
- [ ] `validation.py`: `_glue_reason`. A `glue.*` address is allowed only with `execution=SANDBOX`, and only if the
      module file exists in the archive. `local:!` stays refused.
- [ ] `environments/runner.py`: put the experiment's `glue/` parent on `sys.path` **only** when the guest init sets
      `COMPOSE_SANDBOX=1` (D19). A document can't set it, because it's not under any `run_environment` prefix.
- [ ] `composites/new.vue`: a "Glue code" Python tab (Monaco is already loaded). `viewers/composite/archive.ts`
      packs it on submit. The language server won't know glue interfaces in v1.
- [ ] AI-assisted glue uses the same path; the sandbox is the boundary. An import allow-list ("allowed frameworks")
      is an open question, not a security control.
- [ ] Promotion of glue code: it becomes an untrusted registry entry by PR, then follows steps 1–6.

**Tests**
- [ ] Validation: a `glue.*` address with HPC → refused. With sandbox but the module missing from the archive →
      refused. Present → accepted. `local:!` → refused in all cases.
- [ ] `tests/environments/test_runner.py`: `glue/` is importable only with `COMPOSE_SANDBOX=1`.
- [ ] `webapp/test/archive.test.ts`: the glue tab ends up at `glue/<module>.py` in the archive.

**Gate:** a composite mixing registry components and a glue adapter runs on `FakeSandbox` from the editor.

## Step 8: Connect Firecracker

Four parts. 8a depends on the cluster admins, not on code, so ask for it now.

**8a. Hosts (D17)**
- [ ] Bare-metal x86_64 hosts with KVM, outside RKE2, in their own network segment. The only traffic allowed in is
      compose-api's calls to the agent port. The only traffic allowed out is the build proxy's, to the package
      mirrors.
- [ ] Hardening per Firecracker's production guide: SMT off; KSM off; swap off; ECC memory with TRR; nested
      virtualization off (`kvm_intel.nested=0` or `kvm_amd.nested=0`); host kernel, microcode and the guest kernel
      patched on a named schedule.
- [ ] No store mount, no cluster credentials, and no registry credentials on a host (D15).

**8b. Host agent** (security-critical, kept small; a repository of its own or `compose_api/sandbox/agent/`)
- [ ] Serves mutual TLS only. For each run: it prepares a per-VM jailer chroot with the drives, starts Firecracker
      through the `jailer` (a unique uid/gid, `--netns`, a per-VM cgroup, resource limits, the default seccomp
      filters), streams the inputs in and the results out over vsock, kills the VM at its deadline, and then deletes
      the chroot, the drives and anything the uid left. A VM is never reused.
- [ ] Status, cancel and list by external id. The id is the run's experiment id, so a second submit after a lost
      lease finds the first run (step 2's contract).
- [ ] It does not parse results. It relays bytes, with a byte cap; `results.py` in compose-api is the parser.
- [ ] Build VMs (step 6): a tap device in the VM's network namespace, and the allow-listing proxy to the mirrors.

**8c. Guest (D19)**
- [ ] A minimal guest kernel (`vmlinux`), built by us and pinned by sha256.
- [ ] The guest init, on its own read-only drive. It receives the inputs over vsock, sets `COMPOSE_SANDBOX=1`
      (step 7), runs the runner with `end_time`, and streams `output/`, `events/engine.jsonl` and `results.zip`
      back as one tar.
- [ ] Root filesystems: the trusted builder converts a trusted environment's OCI image to a read-only ext4 image,
      stored by sha256. Untrusted ones come from step 6's build VMs.

**8d. Executor and deployment**
- [ ] `FirecrackerSandbox` (`compose_api/sandbox/firecracker.py`), built on `vm_spec.py` and `results.py`.
      - `submit` picks a host with capacity, writes the run's own copy of the inputs into the experiment directory,
        and sends the request. It returns once the agent holds the inputs (step 2's contract).
      - `status` answers `FAILED` for a run the agent no longer has.
      - It also provides `cancel` and `build`.
- [ ] `SANDBOX_BACKEND=firecracker`, the agent URLs and the CA go in `kustomize/config/compose-api-rke/api.env`, and
      the client certificate goes in as a secret, in a **release PR** (`deploy-guard`).

**8e. First real checks**
- [ ] The biosim-toolkit-sbx test suite and the step 5 cases, run in microVMs; boot time and overhead measured.
- [ ] Inside a run VM: no network interface and no route; the only vsock peer is its own agent.
- [ ] On each host: `/sys/devices/system/cpu/smt/control` reads `off` or `forceoff`; KSM's `run` is 0; no swap; each
      VM's Firecracker runs as its own uid, in its own chroot and cgroup.
- [ ] An external security review of the agent and `results.py`, before step 9.

## Step 9: End users and tenants (use case 3)

Depends on step 8, on the 8e review, and on D0, D4 and D13 being re-decided.

**Changes**
- [ ] Tenancy (D18): a tenant is the run's owner (`owner_sub`) at first. Sandbox runs stay signed-in only (401 when
      anonymous) and private by default (step 3 already stamps ownership).
- [ ] Access: replace the admin-only `sandbox_role` with a role end users can be granted. `sandbox:run` still also
      needs `sandbox_backend != "none"`.
- [ ] Quotas: per-tenant caps on concurrent sandbox runs and on VM-minutes per day. They are checked at submit (429,
      before staging), and again by the worker. The queue's fair share (`requested_by`) already exists.
- [ ] Abuse: the per-run deadline and output caps stay; add a per-tenant cap on stored results, and an alert when a
      tenant keeps hitting its caps.
- [ ] Data: a run's drives and chroot are deleted from its host when the VM ends (8b); results on the store follow
      the run's visibility.
- [ ] Docs and terms for end users: what they may run, and that the sandbox has no network.

**Tests**
- [ ] One tenant cannot read, cancel or list another tenant's sandbox runs (the authorization tests extended to
      `execution=sandbox`).
- [ ] Over quota → 429 and no rows. The worker refuses a run whose tenant went over its quota meanwhile.

**Gate:** not met until the 8e review has passed and the strategy owner has signed off D0 and D13.

---

## Order and dependencies

```
0 ─► 1 ─► 2 ─► 2b ─┬─► 3 ─► 4
                   ├─► 5
                   └─► 6 ─► (lift step 3's explicit-environment limit)
                        7 needs 3 (and 4 for the editor tab)

8a (hosts: ask the admins now) ─► 8b ─► 8c ─► 8d ─► 8e ─► 9
                   2b ───────────────────────────► 8d
```

Steps 3–5 can be built before 2b: 2b removes nothing they use. Steps 3–4 (1d), 5 (1c) and 6 (1b) can still be
**built** independently, each as one PR with no production effect (`sandbox_backend="none"`).

**Audit note (2026-12-07):** they can't be **shown with the untrusted entry** independently. An untrusted entry has
no environment until step 6 makes one, so 1d (step 3) and 1c (step 5) use trusted environments or recorded fake
versions until then. If the demo must be biosim-toolkit-untrusted end to end, do step 6 before 3 and 5.

## Verification summary

| Can be shown before a host exists | Needs step 8 |
|---|---|
| Trust validation and its messages (step 1) | Isolation itself: escapes from a microVM, and side channels between tenants |
| The VM request's properties: no network on runs, read-only drives, caps (step 2b) | That COPASI, tellurium and readdy run in the guest (a real Linux kernel, so this is expected) |
| The results reader's refusals (step 2b) | That the host hardening is in place: SMT, KSM, swap, the jailer |
| Refusal when unconfigured, and never falling back to the privileged builder or SLURM (steps 2, 3, 5, 6) | Boot time, run overhead and build times |
| The full flow on `FakeSandbox`: API, CLI, web UI, compliance, build (steps 3–7) | The agent and the results reader under an external review |
| Tenant separation and quotas on `FakeSandbox` (step 9) | |

## Repo conventions to follow on every step

- `git add` new files **before** `make check`. pre-commit only sees tracked files.
- The SLURM tests need Docker Desktop with ≥ 10 GB memory: a simulation job asks for 8 GB.
- An API change means `make clients` plus a CLI command or flag. `tests/client/test_cli.py` enforces it.
- A new column means an alembic revision written idempotently. A new label key goes in `LABEL_KEYS` first.
- Web UI: `make webapp-check`. Screenshots in the PR.
- Never hard-code a remote path; add helpers to `hpc_utils.py`.
- Commit style: Conventional Commits (`feat(sandbox): ...`).
- The host agent and `results.py` are security-critical: kept small, reviewed, with a test for every refusal.

## Sources (checked 2026-12-08)

- Firecracker FAQ: https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/FAQ.md
- Firecracker production host setup: https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/docs/prod-host-setup.md
- Firecracker jailer: https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/docs/jailer.md
- Firecracker vsock: https://raw.githubusercontent.com/firecracker-microvm/firecracker/main/docs/vsock.md
- Firecracker device hotplug: https://raw.githubusercontent.com/firecracker-microvm/firecracker/v1.16.1/docs/device-hotplug.md
- firecracker-containerd (archived 2026-11-10): https://github.com/firecracker-microvm/firecracker-containerd
- Kata limitations: https://raw.githubusercontent.com/kata-containers/kata-containers/main/docs/Limitations.md
- Kata with Firecracker: https://raw.githubusercontent.com/kata-containers/kata-containers/main/docs/how-to/how-to-use-kata-containers-with-firecracker.md
