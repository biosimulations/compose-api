# Sandbox launch helper contract, version 1

**Status:** draft, 2026-12-22. For review by Jim Schaff and the host-track owner. Nothing here has run on a sandbox node
yet; see [Not yet confirmed](#not-yet-confirmed).

This is the interface between Compose API and the sandbox nodes. Compose's job script calls one program on the node and
Compose reads the files it leaves behind. The real tools and the fake one in Compose's tests both follow this contract.
The reasons for it are in [design §7](first-release-design.md#7-the-launch-helper-contract).

It starts from `Bare-Metal-Ubuntu-Linux/` in UCHHPC/sandbox, branch `platform-dirs`, commit `73e79f0`. It governs
behaviour, not files. Where that repository's three copies differ, this one applies until H1 merges them.

## The two programs

Both are root-owned and installed on every sandbox node. Compose's job script calls only the run command.

| Program | Runs as | What it does |
|---|---|---|
| `fc-compose-run`, the run command | The sandbox account | Carries out one run: has the VM booted, sends the input in, waits, copies the results back, has the VM stopped |
| `fc-jail`, the root helper | Root, through `sudo` | Only five things: installs an approved disk, boots the VM in its jail, reports its status, stops it, cleans up |

Root never streams files and never reads a byte the guest produced.

### The `sudo` rule

`<sandbox account> ALL=(root) NOPASSWD: /usr/local/sbin/fc-jail`

The rule covers nothing else. A compromised sandbox account could call the helper with any arguments, so for that
account the helper:

- takes names and numbers, never paths
- works out the SLURM job from the caller's cgroup, never from an argument
- acts only on that job's own VM
- keeps the VM within its profile
- refuses its debugging features (`--console` and `stop --keep`)

The store's location and namespace come from a root-owned file on the node, never from the caller.

### Version

`CONTRACT_VERSION = 1`. `fc-compose-run version` and `fc-jail version` each print that number alone and exit 0. The job
script checks the run command's version before anything else. The run command checks the helper's version, and the one in
`request.json`, before booting. Any mismatch exits 64.

Any change to the arguments, files, `result.json` fields or exit codes needs a new version. Adding a profile doesn't: a
node that doesn't know the profile exits 65.

## Running a job

```
fc-compose-run run --run-dir D --disk-sha256 H --profile P --wall-seconds S
```

| Argument | Meaning |
|---|---|
| `--run-dir` | The run's directory, `<base>/sandbox/<namespace>/runs/<experiment_id>`. It must be a real directory, not a link |
| `--disk-sha256` | The VM disk's SHA-256: 64 lower-case hex digits |
| `--profile` | The name of a [profile](#vm-size) |
| `--wall-seconds` | The workflow's own time, in whole seconds |

Compose generates every value, and a job can configure nothing else. The run command exits 65 for an unknown or invalid
argument, a run directory anywhere else, or one that already holds results.

### Input

Compose writes these into the run directory before submitting the job:

- **`input/`** holds exactly one file, the submitted archive or document. A researcher's own adapters are inside that
  archive, under `glue/`; the runner unpacks them. Compose refuses an archive over 64 MiB at submission, counted both as
  uploaded and unpacked, so a larger one never reaches a node. That limit is Compose's own and can change without a new
  contract version. The run command doesn't check it.
- **`request.json`** describes the run:

| Field | Type | Meaning |
|---|---|---|
| `contract` | integer | The contract version |
| `input_name` | string | The name of the file in `input/`, with no `/` |
| `file_type` | string | The submitted file's type |
| `end_time` | number | The simulation's end time, passed to the runner as `-n` |
| `batch` | true/false | Whether this is a batch submission. For the record only |
| `checkpoint_seconds` | integer | Passed to the runner as `COMPOSE_CHECKPOINT_SECONDS` |
| `traceparent` | string | Passed to the runner as `PBG_TRACEPARENT` |

### The VM disk

The disk is an ext4 image of the environment SIF's whole root filesystem, labelled `compose-env`, with no journal, plus
an empty `/experiment` directory. Compose prepares it and writes it to `<base>/sandbox/<namespace>/disks/<sha256>.ext4`.
File ownership on the disk has no meaning.

Compose also keeps the list of approved disks, `disks/approved.json`, which only its service account can write:

```json
{"contract": 1, "digests": ["<sha256>"]}
```

The helper boots a disk only if its digest is on that list. It copies the disk into its own root-owned directory on the
node, checks that the copied bytes match the digest, and checks an installed copy again before each use. A digest that
isn't on the list exits 65. A disk that is missing or doesn't match exits 66.

### Inside the guest

- Each run gets a new VM, which is never reused. It has no network device and no credentials, and shares no files with
  the host. Everything goes in and out over vsock.
- The guest mounts the disk by its label with `ro,nosuid,nodev` and runs the workflow with the disk as its root
  directory. `/experiment`, `/tmp` and the home directory are writable and live on the VM's private scratch disk.
- As an unprivileged user, it runs the image's own entry point with the image's own environment variables, as an
  ordinary job's `singularity run` does, with these arguments:
  `run /experiment/<input_name> -o /experiment/output -n <end_time>`
- It adds only `COMPOSE_RUNNER_GLUE=1` and the two variables from `request.json`. Nothing from the host's environment
  goes in.
- The guest's agent takes no other commands. It receives the input, starts the runner, sends back the log and output,
  and stops.
- The host keeps no copy of the runner and builds no environment. Both come from the disk.

## Results

The run command writes three files into the run directory. It writes `result.json` last, under a temporary name and then
renamed, so a `result.json` means the other files are finished.

| How the run ended | `stopped` | `exit_code` | `output.tar` | Run command exits |
|---|---|---|---|---|
| The workflow finished, with or without an error | `exited` | The workflow's | Yes, unless it's too large | 0 |
| It reached `--wall-seconds` | `deadline` | `null` | No | 0 |
| The job got SIGTERM | `cancelled` | `null` | No | 0 |
| The VM ran out of memory and died | `killed` | `null` | No | 0 |
| The VM died for another reason | `killed` | `null` | No | 66 |
| The VM never started the workflow | `not_started` | `null` | No | 66 |

Two failures change the exit code: 66 if the output couldn't be copied, and 67 if cleanup failed. `guest.log` is
written in every case, and is empty if the workflow never started. If the run command exits 64 or 65, it writes none of
the three files.

### `output.tar`

An uncompressed tar whose members are `output` and paths below it. The run command makes it in the guest, as the
workflow's user, with:

```
tar --format=posix --hard-dereference -C /experiment -cf - output
```

- Nothing on the host unpacks it.
- **Size:** at most 512 MiB (`MAX_OUTPUT_BYTES = 536870912`). If the output is larger, the run command stops copying,
  deletes the partial file and sets `collection_complete` to false. `output_bytes` is then the number of bytes received,
  which is above the limit, so Compose can name the limit in the error.
- **A failed copy:** if copying fails or takes longer than `COLLECT_SECONDS`, the partial file is deleted and the run
  command exits 66.

Compose rejects the whole archive if any member breaks these rules:

- only regular files and directories: no links, devices, pipes or sparse files
- only relative paths under `output/`, with no `..`, no duplicates and no two names that differ only in case
- no hidden name directly under `output/`. Hidden names inside its folders are fine, because Zarr results need them
- at most 128 MiB per file, 512 MiB unpacked in total, and 10,000 members

### `guest.log`

Everything the runner prints, stdout and stderr together, unchanged. It is streamed out while the workflow runs, so
destroying the VM loses only what hadn't been sent yet.

It is at most 10 MiB (`MAX_LOG_BYTES = 10485760`). A longer log keeps its first 1 MiB and as much of its end as fits,
with one line between them saying how many bytes were left out.

### `result.json`

A UTF-8 JSON object of at most 64 KiB (`MAX_RESULT_BYTES = 65536`) with exactly these fields:

| Field | Type | Meaning |
|---|---|---|
| `contract` | integer | The contract version |
| `booted` | true/false | Whether the VM booted, as the helper reports it |
| `stopped` | string | `exited`, `deadline`, `cancelled`, `killed` or `not_started`, from the table above |
| `exit_code` | integer or null | The workflow's exit code, as the guest reports it. A process killed by signal N counts as 128 + N |
| `out_of_memory` | true/false | Whether the helper saw the VM run out of memory, or the guest reports that its kernel killed a workflow process for memory |
| `collection_complete` | true/false | Whether `output.tar` is complete |
| `output_bytes` | integer | The size of `output.tar`, or 0 if copying never started |
| `output_sha256` | string or null | Its SHA-256, or null if there is no `output.tar` |
| `log_bytes` | integer | The size of `guest.log` |
| `log_sha256` | string or null | Its SHA-256 |
| `started_at` | string or null | When the runner started, in UTC (ISO 8601), or null if it never did |
| `ended_at` | string or null | When the workflow or VM stopped, in UTC (ISO 8601) |

```json
{
  "contract": 1,
  "booted": true,
  "stopped": "exited",
  "exit_code": 0,
  "out_of_memory": false,
  "collection_complete": true,
  "output_bytes": 20480,
  "output_sha256": "<64 hex digits>",
  "log_bytes": 1312,
  "log_sha256": "<64 hex digits>",
  "started_at": "2026-12-22T15:04:05Z",
  "ended_at": "2026-12-22T15:06:41Z"
}
```

**Trust.** The sandbox account writes all three files, so Compose trusts none of them. A forged `result.json` can only
misreport the submitter's own run, and it never overrides SLURM: a job that SLURM reports as failed, cancelled, timed out
or out of memory is never shown as completed.

### Exit codes

The job script exits with the run command's code.

| Code | Name | Meaning |
|---|---|---|
| 0 | OK | The run command did its job. How the workflow ended is in `result.json` |
| 64 | Contract mismatch | A program or `request.json` has another contract version |
| 65 | Refused | The request is wrong: a bad argument, an unknown profile, an unapproved disk, or a job smaller than its profile |
| 66 | Infrastructure failure | The node is at fault: it couldn't install the disk, boot, reach the guest or copy the output |
| 67 | Cleanup failed | The VM, its scratch disk or its jail couldn't be fully removed |

For every code but 0, the run command also prints a one-line reason to stderr, which goes to the job's log.

## Limits

### VM size

A profile fixes both the VM's size and the job's request. Its numbers never change under the same name; a new size gets a
new name.

| Profile | VM CPUs | VM memory | Scratch | Job CPUs | Job memory |
|---|---|---|---|---|---|
| `default` | 1 | 2048 MiB | 4 GiB | 2 | 2560 MiB |

This size is for the trial. A larger profile is added before pilot researchers get access.

Before booting a VM for the sandbox account, the root helper reads the job's CPU and memory limits from the caller's
cgroup. If either is smaller than the profile's job request, it refuses and the run command exits 65. If either is
missing or unlimited, the node is misconfigured: it refuses and the run command exits 66.

### Time

`--wall-seconds` is the workflow's own time, counted from when the runner starts. Everything else is added on top:

| Constant | Seconds | What it covers |
|---|---|---|
| `SETUP_SECONDS` | 300 | At most 210 to install the disk, and 90 to boot and copy the input in |
| `COLLECT_SECONDS` | 120 | Stopping the VM and copying its output |
| `SPARE_SECONDS` | 60 | A margin, so that a run using every maximum still ends before the SLURM limit |
| `CANCEL_SECONDS` | 20 | Finishing after SIGTERM. Not added to the SLURM limit |

The SLURM limit is the wall time plus 480 seconds, rounded up to a minute. The VM's lifetime, which the helper enforces
even if the run command is gone, is the wall time plus 210 seconds.

| Workflow time | `--wall-seconds` | SLURM limit | VM lifetime |
|---|---|---|---|
| 1 minute | 60 | 9 minutes | 270 seconds |
| 60 minutes | 3600 | 68 minutes | 3810 seconds |

If setup takes longer than its limit, the run command exits 66.

### Stopping

- **At `--wall-seconds`:** if the workflow is still running, the run command destroys the VM and copies no output.
- **On SIGTERM:** at any point in the run, the run command destroys the VM and finishes within `CANCEL_SECONDS`. It
  deletes a partly written `output.tar`. SLURM sends SIGTERM for a cancel and for its own time limit, and the run command
  can't tell them apart, so it always reports `cancelled`. Compose takes the final status from SLURM.
- Stopping a VM never waits for another VM's boot or disk install.

## On the node

### SLURM and the VM

1. A VM never outlives its SLURM job.
2. A VM's CPU and memory stay within what SLURM gave its job.

**Preferred:** the VM's cgroup sits under the job's cgroup, so SLURM's accounting and teardown cover the VM too.

**Fallback, if H2 shows that nesting doesn't work:** the job holds the profile's CPUs and memory while the VM lives, the
helper records the VM's job when it boots, and the cleanup timer stops any VM whose job is gone. A VM can then outlive a
killed job by up to a minute.

**The VM's id is `job-<SLURM job id>`.** The helper refuses any other id, and a second VM for the same job. Jobs are
submitted with `--no-requeue`, so SLURM never runs the same job twice. The experiment id is used only for the run
directory and as a label in the helper's log.

### Cleanup

- However a run ends, the run command has the helper destroy the VM, its scratch disk and its jail before it exits.
- A root timer runs the helper's cleanup every minute and removes what a killed job left behind.
- **After a failed cleanup, the helper boots no more VMs on that node** until the timer or an administrator has removed
  the leftover. Jobs that arrive in the meantime exit 66.
- The helper keeps a root-owned log on the node's own disk: the experiment id, SLURM job, disk digest, start, end,
  outcome and cleanup result. It never records what the workflow read, wrote or printed.

### What UCHHPC provides

- KVM, Firecracker's production host settings, the jailer and local disk space for scratch and installed disks
- cgroup v2, with SLURM limiting each job's CPUs and memory through it (`ConstrainCores` and `ConstrainRAMSpace`)
- a sandbox partition with a time limit of at least 68 minutes, and `KillWait` of at least 30 seconds
- the sandbox account and the `sudo` rule above
- the store mounted **root-squashed** on every sandbox node. This is a requirement: a guest that escapes to root must not
  be able to change the images that trusted runs use
- the sandbox tree beside the namespace directory, not inside it, with the service group able to read and delete in
  `runs/`
- the namespace directory closed to the sandbox account
- **requested, if the storage allows it:** sandbox nodes mount only `<base>/sandbox/`, not the rest of the store

## Not yet confirmed

**With UCHHPC:**

- [ ] The real `KillWait`, and a partition time limit of at least 68 minutes
- [ ] That SLURM limits each job's CPUs and memory through cgroups
- [ ] That the helper, run through `sudo`, still sees the SLURM job's cgroup. The VM id and the size check depend on it
- [ ] Whether 210 seconds is enough to copy a full-size disk to a node

**On a real VM (H1 and H2):**

- [ ] That a VM's cgroup can sit under the SLURM job's cgroup
- [ ] Whether 90 seconds covers checking a full-size disk, booting and copying the input in
- [ ] Whether 120 seconds is enough to stop the workflow and copy out 512 MiB
- [ ] That a workflow runs with 1 CPU. The sandbox repository's script has only used 2
