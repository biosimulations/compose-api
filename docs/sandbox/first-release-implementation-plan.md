# Sandbox first release (Compose track) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to
> implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a signed-in researcher holding "submit untrusted code" run a process-bigraph workflow with run-local
`glue/` adapters in a Firecracker sandbox reached through a dedicated SLURM partition, with the same submit, status
and results experience as today, shipped switched off.

**Architecture:** The submit route classifies each upload (`trusted` / `sandbox(reason)` / `refused`) before staging.
Sandbox submissions carry `route="sandbox"` through the durable submission worker, which `sbatch`es a sandbox job
script under a second SSH identity; the job calls the host track's run command (a fake one in the Docker test
cluster). A sandbox poller holds SLURM's terminal state back, a collector (a secret-free Kubernetes Job in production,
an SSH-based local collector in tests) validates the guest's `output.tar` and publishes accepted files into the run's
ordinary experiment directory, and the worker rehashes them, registers datasets and sets the final status. The runner
gains glue registration as runtime contract 3.

**Tech Stack:** Python 3.13+/3.14, FastAPI, SQLAlchemy async + Postgres (testcontainers), alembic, asyncssh, SLURM
(Docker test cluster `giovtorres/slurm-docker-cluster`), kubernetes client, process-bigraph 1.11.2, Typer CLI
(`compose-api-client`), Nuxt 4 web app.

**Spec:** [`docs/sandbox/first-release-design.md`](first-release-design.md) (approved 2026-12-21). Read it first; this
plan argues from it and cites its sections as §n.

## Global Constraints

- The sandbox ships **off**: `sandbox_mode="off"` by default and the admission flag defaults to stopped. Deploying any
  task changes nothing for users.
- Trusted and anonymous submissions keep today's responses and behaviour; pbest's four operations
  (`run-simulation`, `get-simulations-status-batch`, `get-simulation-status`, `get-simulation-results-file`) keep
  their ids and shapes. Public `JobStatus` values do not change.
- `local:!` is refused on every route. Glue code is never imported by the API.
- Nothing a guest or the sandbox account wrote is trusted: `output.tar`, `guest.log`, `result.json`, the collection
  manifest.
- Remote and store paths come only from `compose_api/simulation/hpc_utils.py`.
- A new column needs an idempotent alembic revision (`ADD COLUMN IF NOT EXISTS`); bump `HEAD` and `NEW_COLUMNS` in
  `tests/common/test_migrations.py`. New tables come from `metadata.create_all` and need no revision.
- Every new API operation sets an explicit `operation_id`, is claimed by a CLI command (`@claims`, with a
  `json_output` option), and is followed by `make clients`.
- Every handler in a router listed in `APP_ROUTERS` reaches the principal through a parameter
  (`tests/api/test_authentication.py`).
- Tests never branch on `slurm_backend.kind`; backend differences are fields on `SlurmBackend`.
- `override_settings` skips validators; validator tests construct `Settings(...)` directly.
- mypy `--strict`, ruff (line length 120). `git add` new files before `make check`.
- Upload limits that already apply to every route (`registry/validation.py`, #657): an archive ≤ 64 MiB, both as
  uploaded and unpacked; its composite documents ≤ 16 MiB in total; members stored or deflated only. Sandbox code reads
  an upload only through `validation._archive_members` and `_documents`, never with `zipfile` directly.
- Proposed limits (§6.3, §6.8): glue ≤ 32 modules, ≤ 256 KiB each, ≤ 1 MiB total; output archive ≤ 512 MiB, ≤ 128 MiB
  per file, ≤ 10,000 members; raw sandbox run directory kept 7 days after a failed or rejected collection.
- **Commits:** each task ends with a commit step. Under this repository's rules a commit needs the user's explicit
  permission for that scope and the explain-back checkpoint (`.claude/rules/uchc-instructor-mode.md`). Use
  Conventional Commits (`feat(sandbox): …`).

## Review Focus

1. **Glue in the wrong place** (a `glue/` folder inside a nested `.omex`, or `glue/pkg/mod.py`): a clear 400 naming the
   file. Never a trusted-route run. Test in Task 7.
2. **An anonymous pbest-style upload containing glue**: 401 saying sign-in is required for your own code. Never a 500.
   Test in Task 9.
3. **Admissions stopped while sandbox runs are queued**: queued runs are held, not failed, and dispatch when admissions
   reopen. Test in Task 14.
4. **Cancel while a run is collecting** (the SLURM job has already ended): 409 "already finished on SLURM", and
   collection still publishes. Test in Task 15.
5. **Output that breaks a limit** (too large, too many members, case-colliding names): the run is FAILED with a reason
   naming the limit, and nothing is published. Tests in Tasks 17 and 19.

---

## File Structure

New package `compose_api/sandbox/`, one responsibility per module:

| File | Responsibility |
|---|---|
| `sandbox/config.py` | `sandbox_configured(settings)` |
| `sandbox/contract.py` | Launch helper contract v1: constants, VM profiles, the SLURM time limit, `SandboxRequest`, `RunResult` (shared by job script, fake run command docs, collector) |
| `sandbox/glue.py` | Scan an upload for glue modules and glue addresses |
| `sandbox/routing.py` | `decide_route`, `check_sandbox_version` (pure) |
| `sandbox/job_script.py` | `SandboxJob`, `sandbox_job_script` (pure) |
| `sandbox/service.py` | `SandboxSimulationService` (SLURM as the sandbox account) |
| `sandbox/poller.py` | `SandboxPoller` (BackendPoller) |
| `sandbox/collect.py` | `stage`, `validate`, `copy` + `main()` for the Job's steps (no DB, no network) |
| `sandbox/collectors.py` | `Collector` protocol, `K8sCollector`, `LocalCollector`, `collection_job` spec |
| `sandbox/publish.py` | `final_status`, `publish` (worker side: rehash, datasets, events, status) |
| `sandbox/disks.py` | Disk preparation Job spec and approved-disks list writer |
| `db/tables/sandbox_tables.py` | `ORMSandboxAdmission`, `ORMSandboxDisk`, `ORMSandboxCollection` |
| `db/services/sandbox_db.py` | `SandboxDatabaseService` |
| `api/routers/sandbox.py` | `/sandbox` admin routes |

Modified: `config.py`, `authorization.py`, `simulation/models.py`, `registry/validation.py`,
`api/routers/simulation.py`, `simulation/handlers.py`, `simulation/labels.py`, `db/tables/hpc_tables.py`,
`db/services/hpc_db.py`, `db/services/simulators_db.py`, `db/services/events_db.py`, `simulation/scheduling.py`,
`simulation/submission_worker.py`, `simulation/hpc_utils.py`, `common/ssh/ssh_service.py`, `dependencies.py`,
`api/main.py`, `environments/runner.py`, `environments/pixi.py` and its eight comparison sites,
`tests/fixtures/slurm_fixtures_backend.py`, `tests/fixtures/slurm_cluster/`, the CLI, the web app.

---

### Task 1: Record the decisions and write the launch helper contract (C0)

**Status (2026-12-22):** written and committed on branch `docs/sandbox-launch-helper-contract`; waiting for review on its
pull request (step 4b). The review happens there, so step 5 comes before it. Tasks 2, 4, 6, 11 to 13 and 16 to 21 were
updated the same day to match the contract. Where this plan and the contract still differ, the contract is right.
Tasks 7, 9 and 21 were updated on 2026-12-23 for the upload limits that release 0.7.141 (#657) added.

**Files:**
- Modify: `docs/sandbox/background-goals-and-strategy.md` (the "Decisions to settle" table rows G7, private catalog,
  specifying components, client routing; the private catalog section; the "Suggested first discussion" paragraph),
  `docs/goals.md` (G6 row line 104, G7 row line 105), `docs/strategy.md` (decision 3, and "The untrusted runtime" in
  §8), `docs/grant/trd3/tracking/DEVIATIONS.md` (D4, proposed), `docs/README.md` (the sandbox row)
- Create: `docs/sandbox/launch-helper-contract.md`
- Delete: `docs/sandbox/FIRECRACKER_CLAUDE_HANDOFF.md`, `docs/sandbox/CLAUDE_CODE_PROMPT.md` (the discussion they
  prepared is finished)

**Interfaces:**
- Produces: contract v1 text whose constants Task 6 copies exactly: `CONTRACT_VERSION = 1`; files `request.json`,
  `input/`, `output.tar`, `guest.log`, `result.json`; run command exit codes `0` ok, `64` contract mismatch, `65`
  refused, `66` infrastructure failure, `67` cleanup failed; `SETUP_SECONDS = 300`, `COLLECT_SECONDS = 120`,
  `SPARE_SECONDS = 60` and `CANCEL_SECONDS = 20`; the size limits; the `default` VM profile; glue switch
  `COMPOSE_RUNNER_GLUE=1`; the `result.json` fields of `RunResult` (Task 6).

- [x] **Step 1:** In the strategy's table, mark the four open rows *Decided (Novrus, 2026-12-20/21; for Jim's review)*
  with the answers from §2 of the design, and link the design. Strike nothing else.
- [x] **Step 2:** Add a dated note to `docs/goals.md` G6 and G7 and to strategy decision 3: the sandbox is one service,
  one backend (a SLURM partition); untrusted code runs only there (link §2).
- [x] **Step 2a (added 2026-12-22):** Update the text those decisions made out of date: the private catalog section
  and "Suggested first discussion" in the sandbox strategy, and "The untrusted runtime" in strategy §8. Draft D4 in
  `DEVIATIONS.md` as PROPOSED, since goals.md §6 sends goal changes there. Jim accepts or rejects it, and an accepted
  entry gets its `Agreed by` line and loses the PROPOSED mark.
- [x] **Step 3:** Write `docs/sandbox/launch-helper-contract.md` from §7: the two programs, the `sudo` rule, the
  version check, invocation (`<run command> run --run-dir D --disk-sha256 H --profile P --wall-seconds S`, and
  `<run command> version` printing the integer), inputs, guest rules, outputs, the `RunResult` JSON schema, exit codes,
  SLURM tracking requirements, stopping, cleanup and host requirements.
- [x] **Step 4a:** Verify: `uv run pre-commit run --files docs/sandbox/*.md docs/goals.md docs/strategy.md` passes, and
  the same for `docs/README.md` and `docs/grant/trd3/tracking/DEVIATIONS.md`. So does `uv run mkdocs build -s`.
- [ ] **Step 4b:** The human gate: review by Jim (D4, the 2026-12-22 decisions in design §2, and the contract) and by the
  host-track owner, who isn't named yet. If Jim accepts D4, fill in its `Agreed by` line and remove PROPOSED before
  merging.
- [x] **Step 5: Commit** `docs(sandbox): record first-release decisions and the launch helper contract`

---

### Task 2: Sandbox settings (C1)

**Files:**
- Modify: `compose_api/config.py`
- Create: `compose_api/sandbox/__init__.py`, `compose_api/sandbox/config.py`
- Test: `tests/sandbox/__init__.py`, `tests/sandbox/test_config.py`

**Interfaces:**
- Produces (fields on `Settings`): `untrusted_code_role: str = ""`,
  `sandbox_mode: Literal["off", "fake", "slurm"] = "off"`, `sandbox_submit_user: str = ""`,
  `sandbox_submit_key_path: str = ""`, `sandbox_submit_known_hosts: str | None = None`,
  `sandbox_slurm_partition: str = ""`, `sandbox_slurm_qos: str = ""`, `sandbox_run_command: str = ""`,
  `sandbox_profile: str = "default"` (a name in the contract's `PROFILES`, Task 6, which holds the CPU and memory
  numbers), `sandbox_max_time_limit_minutes: int = 60` (the workflow's own time), `sandbox_max_active: int = 4`,
  `sandbox_requester_cap: int = 2`, `sandbox_storage_cap_bytes: int = 10 * 1024**3`,
  `sandbox_collector: Literal["k8s", "local"] = "k8s"`, `sandbox_uid: int = 0` (the sandbox account's uid, for the
  owner check in Task 17), `sandbox_raw_retention_days: int = 7`
- Produces: `compose_api/sandbox/config.py::sandbox_configured(settings: Settings) -> bool`

- [ ] **Step 1: Write the failing tests**

```python
def test_untrusted_code_role_may_not_be_everyone() -> None:
    with pytest.raises(ValidationError, match="UNTRUSTED_CODE_ROLE"):
        Settings(untrusted_code_role="user")

@pytest.mark.parametrize("field", [{"sandbox_mode": "fake"}, {"sandbox_collector": "local"}])
def test_test_only_modes_are_refused_in_prod(field: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="namespace=prod"):
        Settings(namespace="prod", **field)

def test_off_is_never_configured() -> None:
    assert sandbox_configured(get_settings()) is False

def test_slurm_mode_needs_every_field_and_the_k8s_collector_backend() -> None:
    complete = dict(sandbox_mode="slurm", sandbox_submit_user="sbx", sandbox_submit_key_path="/k",
                    sandbox_slurm_partition="sandbox", sandbox_slurm_qos="sandbox",
                    sandbox_run_command="/usr/local/bin/fc-compose-run", sandbox_uid=30001, build_backend="k8s")
    with override_settings(**complete) as s:
        assert sandbox_configured(s) is True
    with override_settings(**{**complete, "sandbox_run_command": ""}) as s:
        assert sandbox_configured(s) is False
    with override_settings(**{**complete, "build_backend": "slurm"}) as s:
        assert sandbox_configured(s) is False  # k8s collector needs the k8s build backend
```

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_config.py -v`. Expected: FAIL (fields missing).
- [ ] **Step 3:** Add the fields. Add `untrusted_code_role` to `_admin_role_is_not_everyone`'s field list and its
  `what` dict. Add a model validator that refuses `sandbox_mode == "fake"` or `sandbox_collector == "local"` when
  `namespace == "prod"`, with a message containing `namespace=prod`. Implement `sandbox_configured`: false for `off`.
  Otherwise require a non-empty submit user, key path, partition, QOS and run command, plus `sandbox_uid > 0`. With
  `sandbox_collector == "k8s"`, also require `build_backend == "k8s"`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): settings for the sandbox route, off by default`

---

### Task 3: The "submit untrusted code" permission (C1)

**Files:**
- Modify: `compose_api/authorization.py`
- Test: `tests/sandbox/test_permission.py`, `tests/api/test_current_principal.py`

**Interfaces:**
- Produces: `authorization.may_submit_untrusted(caller: Caller | None) -> bool`; capability
  `"simulations:submit-untrusted"` in `CAPABILITIES`

- [ ] **Step 1: Write the failing tests**

```python
def test_nobody_holds_it_while_the_role_is_unset() -> None:
    assert may_submit_untrusted(FakeCaller("alice", frozenset({"user", "sbx"}))) is False

def test_holders_of_the_role_have_it_and_anonymous_never_does() -> None:
    with override_settings(untrusted_code_role="sbx"):
        assert may_submit_untrusted(FakeCaller("alice", frozenset({"user", "sbx"}))) is True
        assert may_submit_untrusted(FakeCaller("bob", frozenset({"user"}))) is False
        assert may_submit_untrusted(None) is False

def test_environment_admins_do_not_get_it_implicitly() -> None:
    with override_settings(untrusted_code_role="sbx", environment_admin_role="admin"):
        assert may_submit_untrusted(FakeCaller("root", frozenset({"user", "admin"}))) is False
```

Extend the capabilities test in `test_current_principal.py`: with `untrusted_code_role` set and the token carrying
the role, `/auth/me` lists `simulations:submit-untrusted`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_permission.py tests/api/test_current_principal.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Implement `may_submit_untrusted` (role configured and held; no admin bypass, because the five
  permissions are separate) and add it to `CAPABILITIES`.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): the submit-untrusted-code permission and capability`

---

### Task 4: Sandbox tables and database service (C1, C5 data)

**Files:**
- Create: `compose_api/db/tables/sandbox_tables.py`, `compose_api/db/services/sandbox_db.py`,
  `compose_api/sandbox/models.py`
- Modify: the `DatabaseService` / `DatabaseServiceSQL` facade (add `get_sandbox_db()`), the table registry that
  `create_all` imports
- Test: `tests/sandbox/test_sandbox_db.py`

**Interfaces:**
- Produces (pydantic, `sandbox/models.py`):
  - `SandboxAdmission(open: bool, changed_by: str | None, reason: str | None, changed_at: datetime | None)`
  - `DiskState(StrEnum): PREPARING="preparing", READY="ready", FAILED="failed"`
  - `SandboxDisk(environment_version_id: int, state: DiskState, sha256: str | None, size_bytes: int | None, job_name: str | None, error: str | None)`
  - `SandboxCollection(simulation_id: int, hpcrun_id: int, slurm_state: str, slurm_exit_code: str | None, collector_handle: str | None, finished: bool)`
    (`slurm_exit_code` is `sacct`'s, for example `66:0`)
- Produces (tables):
  - `sandbox_admission`: a singleton with `CheckConstraint("id = 1")`, like `ORMDeployment`.
  - `sandbox_disk`: unique `environment_version_id`.
  - `sandbox_collection`: PK `simulation_id`, FK `hpcrun_id`.
- Produces (`SandboxDatabaseService` methods):
  - admission: `admission() -> SandboxAdmission` (no row means stopped);
    `set_admission(open: bool, changed_by: str, reason: str | None) -> SandboxAdmission`.
  - disks: `start_disk(environment_version_id: int, job_name: str) -> SandboxDisk`;
    `finish_disk(environment_version_id: int, sha256: str, size_bytes: int) -> SandboxDisk`;
    `fail_disk(environment_version_id: int, error: str) -> SandboxDisk`;
    `disk_for(environment_version_id: int) -> SandboxDisk | None` (READY only); `disks() -> list[SandboxDisk]`;
    `approved_digests() -> list[str]`.
  - storage: `stored_bytes(owner_sub: str) -> int`, the sum of `size_bytes` of datasets of the owner's simulations
    labelled `execution=sandbox`.
  - collection: `collection(simulation_id: int) -> SandboxCollection | None`;
    `set_collector_handle(simulation_id: int, handle: str) -> None`.

- [ ] **Step 1: Write the failing tests** (fixture `database_service`):

```python
async def test_admission_starts_stopped_and_records_who_changed_it(database_service: DatabaseService) -> None:
    db = database_service.get_sandbox_db()
    assert (await db.admission()).open is False
    changed = await db.set_admission(True, changed_by="auth0|admin", reason="trial")
    assert (changed.open, changed.changed_by, changed.reason) == (True, "auth0|admin", "trial")
    assert (await db.admission()).open is True

async def test_only_ready_disks_count(database_service: DatabaseService, ready_version_id: int) -> None:
    db = database_service.get_sandbox_db()
    await db.start_disk(ready_version_id, job_name="disk-abc")
    assert await db.disk_for(ready_version_id) is None
    await db.finish_disk(ready_version_id, sha256="a" * 64, size_bytes=1024)
    assert (await db.disk_for(ready_version_id)).sha256 == "a" * 64
    assert await db.approved_digests() == ["a" * 64]

async def test_stored_bytes_counts_only_the_owners_sandbox_runs(database_service: DatabaseService) -> None:
    # insert two runs owned by alice (one labelled execution=sandbox with a 100-byte dataset, one ordinary with 50)
    # and one sandbox run owned by bob with 70
    assert await database_service.get_sandbox_db().stored_bytes("alice") == 100
```

`ready_version_id` is a local fixture that seeds a READY environment version (copy the pattern the environment
tests use).

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_sandbox_db.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the tables, the service and the facade accessor, following the existing executor classes
  in `compose_api/db/services/`.
- [ ] **Step 4:** Run the tests and `uv run python -m pytest tests/common/test_migrations.py -v`. Expected: PASS
  (new tables only, so no revision).
- [ ] **Step 5: Commit** `feat(sandbox): admission, disk and collection tables`

---

### Task 5: `/sandbox` admin routes and CLI (C1)

**Files:**
- Create: `compose_api/api/routers/sandbox.py`
- Modify: `compose_api/api/main.py` (`APP_ROUTERS` gains `"sandbox"`), `clients/python/compose_api_client/cli/commands.py`
- Regenerate: `make clients`
- Test: `tests/api/test_sandbox_routes.py`, `tests/client/test_cli.py`

**Interfaces:**
- Consumes: `SandboxDatabaseService` (Task 4), `EnvironmentAdmin` (`authorization.py:82`)
- Produces:
  - `config = RouterConfig(router=APIRouter(), prefix="/sandbox", dependencies=[Depends(get_optional_principal)])`
  - `GET /sandbox/admission`, operation `get-sandbox-admission`: returns `SandboxAdmission`; environment admins only.
  - `PUT /sandbox/admission`, operation `set-sandbox-admission`, body `AdmissionChange(open: bool, reason: str | None)`:
    returns `SandboxAdmission`.
  - `GET /sandbox/disks`, operation `list-sandbox-disks`: returns `list[SandboxDisk]`.
  - CLI group `sandbox`: `compose-api sandbox admission` (show), `sandbox admission --open/--stop [--reason]`,
    `sandbox disks`, each with `json_output`.

- [ ] **Step 1: Write the failing tests** (pattern: `tests/api/test_authorization.py`'s `http` fixture and `_as(caller)`
  override of `get_caller`):

```python
async def test_only_environment_admins_see_or_change_admission(http: AsyncClient) -> None:
    with override_settings(environment_admin_role="admin"):
        _as(None); assert (await http.get("/sandbox/admission")).status_code == 401
        _as(ALICE); assert (await http.put("/sandbox/admission", json={"open": True})).status_code == 403
        _as(COMPOSE_ADMIN)
        r = await http.put("/sandbox/admission", json={"open": True, "reason": "trial"})
        assert r.status_code == 200 and r.json()["open"] is True and r.json()["changed_by"] == COMPOSE_ADMIN.subject
        assert (await http.get("/sandbox/admission")).json()["open"] is True
```

In `test_cli.py`, add `invoke("sandbox", "admission", "--stop", "--json")` against the FakeService, and assert the PUT
body `{"open": false, "reason": null}`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/api/test_sandbox_routes.py tests/client/test_cli.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Implement the router, register it, add the CLI group, then run `make clients`.
- [ ] **Step 4:** Run the tests plus `tests/api/test_authentication.py`. Expected: PASS (every handler reaches the
  principal through `EnvironmentAdmin`).
- [ ] **Step 5: Commit** `feat(sandbox): admission switch endpoints and CLI`

---

### Task 6: The contract module (C0 in code)

**Files:**
- Create: `compose_api/sandbox/contract.py`
- Modify: `compose_api/sandbox/config.py`
- Test: `tests/sandbox/test_contract.py`, `tests/sandbox/test_config.py`

**Interfaces:**
- Produces:
  - `CONTRACT_VERSION: Final = 1`; `REQUEST_FILE = "request.json"`; `INPUT_DIR = "input"`;
    `OUTPUT_ARCHIVE = "output.tar"`; `GUEST_LOG = "guest.log"`; `RESULT_FILE = "result.json"`;
    `GLUE_ENV = "COMPOSE_RUNNER_GLUE"`.
  - Times: `SETUP_SECONDS = 300`; `COLLECT_SECONDS = 120`; `SPARE_SECONDS = 60`; `CANCEL_SECONDS = 20`.
  - Sizes: `MAX_OUTPUT_BYTES = 512 * 1024**2`; `MAX_LOG_BYTES = 10 * 1024**2`; `MAX_RESULT_BYTES = 64 * 1024`.
  - `@dataclass(frozen=True) Profile(vm_cpus: int, vm_memory_mib: int, scratch_gib: int, job_cpus: int, job_memory_mib: int)`;
    `PROFILES: Final = {"default": Profile(1, 2048, 4, 2, 2560)}`. A profile's numbers never change under the same name.
  - `def slurm_time_limit_minutes(wall_seconds: int) -> int`: the workflow's time plus `SETUP_SECONDS`,
    `COLLECT_SECONDS` and `SPARE_SECONDS`, rounded up to a minute.
  - `class ExitCode(IntEnum): OK=0, CONTRACT_MISMATCH=64, REFUSED=65, INFRASTRUCTURE=66, CLEANUP_FAILED=67`.
  - `class SandboxRequest(BaseModel)`: `contract: int`, `input_name: str`, `file_type: str`, `end_time: float`,
    `batch: bool`, `checkpoint_seconds: int`, `traceparent: str`.
  - `class RunResult(BaseModel, extra="forbid", strict=True)`: `contract: int`, `booted: bool`,
    `stopped: Literal["exited", "deadline", "cancelled", "killed", "not_started"]`, `exit_code: int | None`,
    `out_of_memory: bool`, `collection_complete: bool`, `output_bytes: int`, `output_sha256: str | None`,
    `log_bytes: int`, `log_sha256: str | None`, `started_at: str | None`, `ended_at: str | None`.
  - `def parse_result(data: bytes) -> RunResult`: raises `ValueError` above `MAX_RESULT_BYTES`, on invalid JSON, on
    duplicate keys, or on a schema mismatch.
- Changes: `sandbox_configured` (Task 2) is also false when `sandbox_profile` isn't in `PROFILES`.

- [ ] **Step 1: Write the failing tests:** `slurm_time_limit_minutes(60) == 9` and `slurm_time_limit_minutes(3600) == 68`;
  an unknown `sandbox_profile` means not configured; a round trip of a valid `RunResult`; `parse_result` rejects
  `b'{"contract":1,"contract":1,...}'` (duplicate keys), an unknown field, a string `exit_code` and 65 KiB of
  whitespace.
- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_contract.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Detect duplicates with `json.loads(..., object_pairs_hook=...)`.
- [ ] **Step 4:** Run. Expected: PASS. Check the constants against `docs/sandbox/launch-helper-contract.md` (Task 1).
- [ ] **Step 5: Commit** `feat(sandbox): launch helper contract v1 in code`

---

### Task 7: Glue scanning and glue-aware validation (C2)

**Files:**
- Create: `compose_api/sandbox/glue.py`
- Modify: `compose_api/registry/validation.py`
- Test: `tests/sandbox/test_glue.py`, `tests/registry/test_validation_glue.py`

**Interfaces:**
- Produces:
  - `GLUE_DIR = "glue/"`, `MAX_GLUE_MODULES = 32`, `MAX_GLUE_MODULE_BYTES = 256 * 1024`,
    `MAX_GLUE_TOTAL_BYTES = 1024 * 1024`.
  - `@dataclass(frozen=True) GlueModule(name: str, sha256: str, size: int)`.
  - `@dataclass(frozen=True) GlueScan(modules: tuple[GlueModule, ...], addresses: frozenset[str], problems: tuple[str, ...])`,
    with property `present -> bool` (modules or addresses) and `digests() -> dict[str, str]` (name → sha256).
  - `def scan_glue(path: Path, file_type: SimulationFileType) -> GlueScan`. `addresses` holds the targets
    `glue.<module>.<Class>` named by `local:` addresses, in string or dict form. It raises `SubmissionRejectedError` for
    an upload that is over the upload limits or can't be read, as `validate_submission` does.
- Modifies: `validate_submission`, `find_violations`, `check_address`, `class_targets`, `unregistered_violations` and
  `unprovided_violations` each gain a keyword `glue: frozenset[str] = frozenset()`. A target in `glue` is skipped by
  the registry checks only; `_unsafe_reason` still runs first, so `local:!glue.x.Y` stays `always_rejected`.

- [ ] **Step 1: Write the failing tests** (build OMEX archives in `tmp_path` with `zipfile`):

```python
def test_top_level_glue_modules_are_hashed_and_their_addresses_collected(tmp_path: Path) -> None:
    omex = _omex(tmp_path, {"doc.pbg": _doc("local:glue.units.ConcentrationToCount"), "glue/units.py": b"x = 1\n"})
    scan = scan_glue(omex, SimulationFileType.OMEX)
    assert scan.present and not scan.problems
    assert scan.digests() == {"units": hashlib.sha256(b"x = 1\n").hexdigest()}
    assert scan.addresses == frozenset({"glue.units.ConcentrationToCount"})

@pytest.mark.parametrize("member,problem", [
    ("glue/pkg/mod.py", "glue/pkg/mod.py: glue modules are single .py files directly under glue/"),
    ("glue/Units.py", "glue/Units.py: module names are lower case"),
    ("glue/_private.py", "glue/_private.py: module names are lower case"),
    ("glue/units.so", "glue/units.so: glue modules are single .py files directly under glue/"),
])
def test_malformed_glue_members_are_problems(tmp_path: Path, member: str, problem: str) -> None:
    assert scan_glue(_omex(tmp_path, {"doc.pbg": _doc(), member: b""}), SimulationFileType.OMEX).problems == (problem,)

def test_glue_inside_a_nested_archive_is_a_problem_and_still_present(tmp_path: Path) -> None:  # Review Focus 1
    inner = _zip_bytes({"glue/units.py": b""})
    scan = scan_glue(_omex(tmp_path, {"doc.pbg": _doc(), "inner.omex": inner}), SimulationFileType.OMEX)
    assert scan.present and scan.problems == ("inner.omex/glue/units.py: glue/ must be at the top of the submitted archive",)

def test_an_address_naming_a_missing_module_is_a_problem(tmp_path: Path) -> None:
    scan = scan_glue(_omex(tmp_path, {"doc.pbg": _doc("local:glue.missing.X")}), SimulationFileType.OMEX)
    assert scan.problems == ("local:glue.missing.X: glue/missing.py is not in the archive",)

def test_limits(tmp_path: Path) -> None:
    members = {f"glue/m{i}.py": b"" for i in range(33)}
    assert "at most 32 glue modules" in scan_glue(_omex(tmp_path, {"doc.pbg": _doc(), **members}), SimulationFileType.OMEX).problems[0]

@pytest.mark.parametrize("member", ["glue/units.py", "data.csv"])
def test_an_archive_that_unpacks_past_the_upload_limit_is_refused(tmp_path: Path, member: str) -> None:
    omex = _omex(tmp_path, {"doc.pbg": _doc(), member: b"#" * (65 * 1024**2)})  # deflated: about 64 KiB on disk
    with pytest.raises(SubmissionRejectedError, match="64 MiB"):
        scan_glue(omex, SimulationFileType.OMEX)
```

In `test_validation_glue.py`: `validate_submission(..., glue=frozenset({"glue.units.C"}))` returns no violation for
`local:glue.units.C`. The same address without `glue=` is a registry violation. `local:!glue.units.C` is
`always_rejected` with or without `glue=`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_glue.py tests/registry/test_validation_glue.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Implement `scan_glue` over `validation._archive_members(validation._read_upload(path), path.name)`, which
  reads the top level and nested archives within the upload limits. Don't open the archive with `zipfile`: the scan runs
  on every upload before it is validated, so it must not read more than the check would. Each name starts with
  `<path.name>/`; without that prefix, `glue/…` is at the top and any other `…/glue/…` is a problem. Turn
  `validation._READ_FAILURES` into `SubmissionRejectedError`, as `find_unsafe_files` does. Use `validation._documents` /
  `_addresses` / `_split_address` for addresses. Enforce the glue limits while reading. Thread `glue` through the
  validation functions.
- [ ] **Step 4:** Run the tests and `tests/api/test_submission_rejection.py`. Expected: PASS, with rejection behaviour
  unchanged.
- [ ] **Step 5: Commit** `feat(sandbox): scan uploads for run-local glue`

---

### Task 8: The routing decision (C2)

**Files:**
- Modify: `compose_api/simulation/models.py`: add `class Execution(StrEnum): HPC="hpc", SANDBOX="sandbox"` and
  `class Route(StrEnum): SLURM="slurm", SANDBOX="sandbox"`
- Create: `compose_api/sandbox/routing.py`
- Test: `tests/sandbox/test_routing.py`

**Interfaces:**
- Consumes: `GlueScan` (Task 7), `may_submit_untrusted` (Task 3), `SandboxDisk` (Task 4)
- Produces:
  - `@dataclass(frozen=True) Trusted()`; `@dataclass(frozen=True) Sandboxed(reason: str)`;
    `@dataclass(frozen=True) Refused(status: int, reason: str)`; `RouteDecision = Trusted | Sandboxed | Refused`.
  - `@dataclass(frozen=True) RouteInputs(caller: Caller | None, execution: Execution | None, glue: GlueScan, visibility: Visibility | None, simulator: str | None, configured: bool, admission_open: bool, stored_bytes: int, storage_cap_bytes: int)`.
  - `def decide_route(inputs: RouteInputs) -> RouteDecision`.
  - `def check_sandbox_version(version: EnvironmentVersion, disk: SandboxDisk | None, glue: GlueScan) -> Refused | None`.
  - `GLUE_CONTRACT = 3`.

- [ ] **Step 1: Write the failing table test**

```python
GLUE = GlueScan(modules=(GlueModule("units", "a" * 64, 6),), addresses=frozenset({"glue.units.C"}), problems=())
NONE = GlueScan((), frozenset(), ())
OK = dict(caller=SBX, execution=None, glue=GLUE, visibility=None, simulator=None, configured=True,
          admission_open=True, stored_bytes=0, storage_cap_bytes=100)

@pytest.mark.parametrize("change,expected", [
    ({"glue": NONE}, Trusted()),
    ({}, Sandboxed("glue.units is your own code")),
    ({"glue": NONE, "execution": Execution.SANDBOX}, Sandboxed("execution=sandbox was requested")),
    ({"caller": None}, Refused(401, "running your own code requires signing in")),                     # Review Focus 2
    ({"caller": ALICE}, Refused(403, "you do not hold the permission to submit untrusted code")),
    ({"execution": Execution.HPC}, Refused(400, "this run contains your own code and runs only in the sandbox")),
    ({"configured": False}, Refused(409, "the sandbox is not accepting runs")),
    ({"admission_open": False}, Refused(409, "the sandbox is not accepting runs")),
    ({"visibility": Visibility.PUBLIC}, Refused(400, "sandbox runs are private; public visibility is not allowed")),
    ({"stored_bytes": 101}, Refused(429, "your sandbox results use 101 bytes of your 100-byte limit")),
    ({"simulator": "viva-pde-particle"}, Refused(400, "glue code runs only on environment versions, not prebuilt simulators")),
    ({"glue": replace(GLUE, problems=("p1", "p2"))}, Refused(400, "p1; p2")),
])
def test_decide_route(change: dict[str, object], expected: RouteDecision) -> None:
    with override_settings(untrusted_code_role="sbx"):
        assert decide_route(RouteInputs(**{**OK, **change})) == expected
```

Here `SBX = FakeCaller("alice", frozenset({"user", "sbx"}))` and `ALICE` lacks `sbx`. Checks run in the table's row
order (§6.2). Add `check_sandbox_version` cases:
- a missing disk gives `Refused(409, "registry_env@7 is not prepared for the sandbox")`;
- `runtime_contract=2` with glue gives
  `Refused(409, "registry_env@7 predates glue support; use a version built with runtime contract 3")`;
- `runtime_contract=2` without glue gives `None`;
- `state=RETIRED` gives `Refused(400, ...)`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_routing.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Reasons name the first glue module (`glue.<name> is your own code`).
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): decide each submission's route before staging`

---

### Task 9: Route submissions (C2)

**Files:**
- Create: `alembic/versions/5d1f7a3c9e20_submission_route.py` (revision `5d1f7a3c9e20`, down_revision
  `1b7e4c9a2d58`: `ALTER TABLE submission ADD COLUMN IF NOT EXISTS route VARCHAR(16) NOT NULL DEFAULT 'slurm'`;
  the downgrade uses `DROP COLUMN IF EXISTS`)
- Modify:
  - `compose_api/db/tables/hpc_tables.py` (`ORMSubmission.route`)
  - `compose_api/simulation/models.py` (`SubmissionSpec.route: Route = Route.SLURM`, `Submission.route: Route = Route.SLURM`,
    `SimulationRequest.glue: dict[str, str] = {}`, `SubmissionState.COLLECTING = "collecting"`; the `state` column is a
    string, so no enum migration)
  - `compose_api/db/services/simulators_db.py` (write `route`)
  - `compose_api/db/services/hpc_db.py` (`_submission` reads it)
  - `compose_api/simulation/labels.py` (`LABEL_KEYS` gains `execution` and `execution_reason`)
  - `compose_api/simulation/handlers.py` (`run_simulation` gains `route: Route = Route.SLURM`)
  - `compose_api/api/routers/simulation.py`
  - `tests/common/test_migrations.py` (`HEAD = "5d1f7a3c9e20"`, `NEW_COLUMNS["submission"] = {"route"}`)
  - the CLI `run` command and `ComposeSession.submit` (`execution: str | None = None`; `--sandbox` flag; after
    submitting, print `execution: sandbox (<reason>)` to stderr)
- Regenerate: `make clients`
- Test: `tests/api/test_sandbox_submission.py`, `tests/client/test_cli.py`

**Interfaces:**
- Consumes: `scan_glue`, `decide_route`, `check_sandbox_version`, `may_submit_untrusted`,
  `SandboxDatabaseService.admission/disk_for/stored_bytes`, `sandbox_configured`
- Produces:
  - `submit_simulation(..., execution: Annotated[Execution | None, Query(description=...)] = None)`.
  - Response `SimulationExperiment.metadata`: `{"execution": "sandbox", "execution_reason": reason}` for sandbox runs
    and `{"execution": "hpc"}` otherwise.
  - Sandbox runs are inserted with `route=Route.SANDBOX`, `queue="sandbox"`, labels `execution=sandbox` and
    `execution_reason=<reason>`, and `request.glue = scan.digests()`.
  - `_inferred(..., allow_build: bool = True)`: with `allow_build=False`, a case that needs a mash-up or a new build
    raises `HTTPException(409, "this run needs a new environment build, which sandbox runs cannot start; name an environment version prepared for the sandbox")`.

- [ ] **Step 1: Write the failing tests** (template: `tests/api/test_interval_limits.py`'s `submitted` fixture, which
  monkeypatches `run_simulation` and captures its kwargs; caller via `app.dependency_overrides[get_optional_principal]`):

```python
async def test_glue_from_a_permitted_caller_is_routed_to_the_sandbox(http_api_client, sandbox_ready, submitted) -> None:
    r = await _submit(http_api_client, _glue_omex(), caller=SBX_PRINCIPAL, environment="registry_env", environment_version=7)
    assert r.status_code == 200
    assert r.json()["metadata"] == {"execution": "sandbox", "execution_reason": "glue.units is your own code"}
    call = submitted.calls[-1]
    assert call.route == Route.SANDBOX and call.queue == "sandbox"
    assert call.simulation_request.labels["execution"] == "sandbox"
    assert call.simulation_request.glue == {"units": GLUE_SHA}

async def test_anonymous_glue_is_401_and_nothing_is_staged(http_api_client, sandbox_ready, submitted) -> None:  # Review Focus 2
    r = await _submit(http_api_client, _glue_omex(), caller=None)
    assert r.status_code == 401 and "signing in" in r.json()["detail"] and submitted.calls == []

async def test_trusted_uploads_are_unchanged(http_api_client, submitted) -> None:
    r = await _submit(http_api_client, _trusted_pbg(), caller=None)
    assert r.status_code == 200 and r.json()["metadata"] == {"execution": "hpc"} and submitted.calls[-1].route == Route.SLURM

async def test_a_version_without_a_disk_is_409(http_api_client, sandbox_ready_without_disk, submitted) -> None: ...
async def test_admission_stopped_is_409(http_api_client, sandbox_stopped, submitted) -> None: ...
async def test_inference_that_needs_a_build_is_409(http_api_client, sandbox_ready, submitted) -> None: ...
```

Each `...` test asserts the status, the reason text from Task 8 (or the `allow_build=False` message) and
`submitted.calls == []`. `_submit(client, upload: bytes, caller, **params)` is a local helper that posts the upload
with query parameters.

Fixtures: `sandbox_ready` runs `override_settings(sandbox_mode="fake", untrusted_code_role="sbx", …complete
fields…)`, opens admission, and records a READY disk for `registry_env@7` with `runtime_contract=3`. The variants
change one thing each.

Add to `test_cli.py`: `invoke("run", doc, "--sandbox")` sends `execution=sandbox` and prints `execution: sandbox (...)`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/api/test_sandbox_submission.py tests/common/test_migrations.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Wire the router. After reading the upload, it scans the glue and gathers the routing inputs (stored
  bytes only when the caller is signed in). Then it calls `decide_route`.
  - If the scan raises `SubmissionRejectedError`: unlink the upload and answer 400, as for `validate_submission`.
  - On `Refused`: unlink the upload and raise `HTTPException(status, reason)`.
  - On `Sandboxed`:
    1. Infer with `allow_build=False` when nothing was named.
    2. Validate with `glue=scan.addresses`.
    3. Resolve the version with `version_for`, then call `check_sandbox_version`.
    4. Call `run_simulation(..., route=Route.SANDBOX, queue="sandbox")`.
- [ ] **Step 4:** Run the new tests plus `tests/api/test_interval_limits.py`, `tests/api/test_submission_rejection.py`
  and `tests/common/test_migrations.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): route glue submissions to the sandbox and announce it`

---

### Task 10: Glue registration in the runner (C7, runtime contract 3)

**Files:**
- Modify:
  - `compose_api/environments/runner.py`
  - `compose_api/environments/pixi.py` (`RUNTIME_CONTRACT = 3`, `SUPPORTED_RUNTIME_CONTRACTS = frozenset({2, 3})`)
  - every comparison site: `environments/service.py:417,477`, `environments/compliance_runs.py:60`,
    `environments/contents.py:64`, `environments/admission.py:22`, `simulation/build_k8s.py:1344`,
    `api/routers/registry.py:457`
  - `webapp/app/pages/environments/[name]/index.vue:200`, `webapp/app/pages/environments/[name]/versions/[number].vue:111`
- Test: `tests/environments/test_runner.py`, plus the existing tests of each comparison site

**Interfaces:**
- Produces:
  - `runner.GLUE_ENV = "COMPOSE_RUNNER_GLUE"`.
  - `runner.register_glue(core: object, workdir: Path, document: dict[str, Any]) -> list[str]`, which returns the
    registered link names. `run` calls it between `load_document` and `Composite(...)` only when
    `os.environ.get(GLUE_ENV) == "1"`. The runner stays standard-library plus process-bigraph only.
  - Comparisons become `version.runtime_contract in pixi.SUPPORTED_RUNTIME_CONTRACTS`. Web pages use `>= 2`.

- [ ] **Step 1: Write the failing tests** (the subprocess `_run` helper, `workdir` fixture):

```python
def _glue_omex(workdir: Path) -> Path:  # doc.pbg wiring local:glue.double.Double, glue/double.py defining a Step
    ...

def test_glue_is_registered_when_the_sandbox_switch_is_on(workdir: Path) -> None:
    _run([sys.executable], workdir, "run", str(_glue_omex(workdir)), "-o", "out", "-n", "1", env={"COMPOSE_RUNNER_GLUE": "1"})
    assert _doubled(workdir / "out") == [2.0, 4.0]

def test_glue_is_not_found_without_the_switch(workdir: Path) -> None:
    result = subprocess.run([sys.executable, str(RUNNER), "run", str(_glue_omex(workdir)), "-o", "out"], cwd=workdir,
                            capture_output=True, text=True, env={**os.environ, "PYTHONPATH": ""})
    assert result.returncode != 0 and "no link found" in result.stderr

def test_bang_glue_still_fails_even_with_the_switch(workdir: Path) -> None: ...
```

- [ ] **Step 2:** Run `uv run python -m pytest tests/environments/test_runner.py -v -k glue`. Expected: FAIL.
- [ ] **Step 3:** Implement `register_glue`:
  1. Insert `workdir` at the front of `sys.path`.
  2. For each distinct `local:glue.<m>.<C>` address in the document (string or dict form; skip `!` targets), import
     `glue.<m>` with `importlib.import_module` and `getattr` the class.
  3. Call `core.register_link(f"glue.{m}.{C}", cls)`.

  Then switch every comparison site to the supported set.
- [ ] **Step 4:** Run `uv run python -m pytest tests/environments/ tests/simulation/test_build_k8s.py tests/api/ -q`.
  Expected: PASS. Contract-2 versions are still accepted everywhere.
- [ ] **Step 5: Commit** `feat(runner): register run-local glue classes (runtime contract 3)`

---

### Task 11: Sandbox paths and the sandbox job script (C3)

**Files:**
- Modify: `compose_api/simulation/hpc_utils.py`
- Create: `compose_api/sandbox/job_script.py`
- Test: `tests/sandbox/test_job_script.py`

**Interfaces:**
- Produces (`hpc_utils`):
  - Cluster side, the sibling of `_namespace_path()`: `get_sandbox_root() -> Path`, which is
    `Path(simulation_store_base_path) / "sandbox" / namespace`.
  - `get_sandbox_run_dir(experiment_id: str) -> Path` (`root/runs/<id>`).
  - `get_sandbox_disk_file(sha256: str) -> Path` (`root/disks/<sha256>.ext4`).
  - `get_sandbox_approved_disks_file() -> Path` (`root/disks/approved.json`).
  - API mount side: `get_internal_sandbox_run_dir(experiment_id: str, namespace: Namespace) -> Path`, which is
    `Path(internal_mount_dir) / "sandbox" / namespace.value / "runs" / experiment_id`.
- Produces (`job_script`):
  - `@dataclass(frozen=True) SandboxJob(job_name: str, run_dir: str, partition: str, qos: str, cpus: int, memory_mib: int, wall_seconds: int, run_command: str, disk_sha256: str, profile: str)`.
  - `def sandbox_job_script(job: SandboxJob) -> str`.
  - `wall_seconds` is the workflow's own time and goes to `--wall-seconds` unchanged. The `#SBATCH --time` header is
    `slurm_time_limit_minutes(wall_seconds)` (Task 6). The job is submitted with `#SBATCH --no-requeue`.

- [ ] **Step 1: Write the failing tests** (pattern: `tests/observability/test_job_script.py`, running bash with a fake
  command on `PATH`):

```python
def test_headers_request_the_sandbox_partition_and_the_profiles_job_size() -> None:
    text = sandbox_job_script(JOB)
    assert "#SBATCH --partition=sandbox" in text and "#SBATCH --mem=2560M" in text and "#SBATCH --output=/r/x/job.out" in text
    assert "#SBATCH --cpus-per-task=2" in text and "#SBATCH --time=68" in text and "#SBATCH --no-requeue" in text
    assert "singularity" not in text and "results.zip" not in text and "events/" not in text

def test_a_one_minute_run_keeps_its_whole_minute() -> None:
    text = sandbox_job_script(replace(JOB, wall_seconds=60))
    assert "--wall-seconds 60" in text and "#SBATCH --time=9" in text

def test_a_contract_mismatch_exits_64_before_running(tmp_path: Path) -> None:
    rc, calls = _run_script(tmp_path, fake_version="2")
    assert rc == 64 and calls == ["version"]

def test_the_run_command_gets_only_generated_arguments(tmp_path: Path) -> None:
    rc, calls = _run_script(tmp_path, fake_version="1")
    assert rc == 0 and calls == ["version", f"run --run-dir /r/x --disk-sha256 {'a'*64} --profile default --wall-seconds 3600"]

def test_sigterm_is_forwarded_and_the_run_commands_exit_code_kept(tmp_path: Path) -> None: ...
```

`JOB` has the `default` profile's `cpus=2` and `memory_mib=2560`, and `wall_seconds=3600`.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_job_script.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the helpers and the template: SBATCH headers, `set -euo pipefail`, version check, the run
  command in the background with a TERM trap that forwards and waits, and its exit code as the job's.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): sandbox paths and job script`

---

### Task 12: Sandbox account, partition and fake run command in the test cluster (C3)

**Files:**
- Modify: `compose_api/common/ssh/ssh_service.py` (add `get_sandbox_ssh_service() -> SSHService`: the same host and
  port as `get_ssh_service`, with `username=sandbox_submit_user`, `key_path=Path(sandbox_submit_key_path)` and
  `known_hosts` from `sandbox_submit_known_hosts`)
- Create:
  - `tests/fixtures/slurm_cluster/sandbox/provision.sh`
  - `tests/fixtures/slurm_cluster/sandbox/fake-run-command.sh` (installed as `/usr/local/bin/fc-compose-run`)
- Modify: `tests/fixtures/slurm_fixtures_backend.py`, `tests/conftest.py`
- Test: `tests/sandbox/test_sandbox_cluster.py`

**Interfaces:**
- Produces:
  - `SlurmBackend` gains `sandbox: SandboxBackend | None`, where
    `@dataclass(frozen=True) SandboxBackend(user: str, uid: int, key_path: Path, partition: str, qos: str, run_command: str)`.
    It is `None` for `cluster`, so tests needing it skip there.
  - Fixture `sandbox_backend(slurm_backend) -> Iterator[SandboxBackend]`: skips when `slurm_backend.sandbox is None`
    and applies `override_settings(sandbox_mode="fake", sandbox_submit_user=…, sandbox_submit_key_path=…,
    sandbox_slurm_partition="sandbox", sandbox_slurm_qos="sandbox",
    sandbox_run_command="/usr/local/bin/fc-compose-run", sandbox_uid=30001, sandbox_collector="local")`.
  - Fake run command behaviour, selected by `/data/fake-sandbox-behavior`. The default is `ok`; the others are `fail`,
    `hang`, `symlink-output`, `symlink-run-dir`, `bad-tar`, `oversize`, `too-large`, `refuse` and `forged-result`. It is
    bash only; the image has no process-bigraph.
    - `ok` writes `output.tar`, holding `output/results_fake.pber` (a fixed JSON emitter table derived from the input's
      sha256), a `guest.log`, and a valid `result.json`. It makes the archive with the contract's `tar` command.
    - `fail` writes the same files with `exit_code: 1`, and exits 0.
    - `hang` prints one line and never finishes. The fake enforces `--wall-seconds` itself, as the real one does;
      otherwise a 1-minute test would wait for SLURM's 9-minute limit. At that limit it writes `guest.log` and a
      `result.json` with `stopped: "deadline"`, no `output.tar`, and exits 0.
    - On SIGTERM, whatever the behaviour, it does the same with `stopped: "cancelled"`.
    - `oversize` has one member above the per-file limit. `too-large` writes no `output.tar` and reports `output_bytes`
      above `MAX_OUTPUT_BYTES`. `refuse` writes nothing and exits 65.

- [ ] **Step 1: Write the failing tests** (`@pytest.mark.slurm`):

```python
async def test_the_sandbox_account_runs_on_the_sandbox_partition(sandbox_backend: SandboxBackend) -> None:
    out = await get_sandbox_ssh_service().run_command("sbatch --parsable -p sandbox -q sandbox --wrap 'id -un'")
    ...  # wait; job.out says the sandbox user

async def test_the_sandbox_account_cannot_traverse_the_ordinary_tree(sandbox_backend: SandboxBackend) -> None:
    rc, _, _ = await get_sandbox_ssh_service().run_command(f"ls {_namespace_path()}/sims", check=False)
    assert rc != 0

async def test_the_fake_run_command_honours_the_contract(sandbox_backend: SandboxBackend) -> None:
    # write request.json and input/ into a run dir as the sandbox account, run `fc-compose-run run …`, then
    # parse_result(result.json) is valid and output.tar lists output/results_fake.pber

async def test_the_fake_run_command_stops_at_the_wall_time_and_on_sigterm(sandbox_backend: SandboxBackend) -> None:
    # with `hang`: `--wall-seconds 2` gives stopped == "deadline"; SIGTERM gives "cancelled". Both exit 0 and leave
    # guest.log and result.json but no output.tar
```

Use `SSHService.run_command` as the existing SLURM tests do.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_sandbox_cluster.py -m slurm -v`. Expected: FAIL.
- [ ] **Step 3:** In `selected_slurm_backend` for `container`, run `provision.sh` with `docker compose exec` in
  `slurmctld` and `cpu-worker`. It must:
  - create user `sandbox` (uid 30001) with an authorized key from the session key pair;
  - create the partition (`scontrol create partitionname=sandbox nodes=ALL`) and QOS (`sacctmgr -i add qos sandbox`),
    and associate the user;
  - create `<base>/sandbox/test/{runs,disks}` owned by `sandbox`, readable by root;
  - make the namespace directory `0750 root:root`;
  - install the fake run command.
- [ ] **Step 4:** Run. Expected: PASS. Then run the existing SLURM suite: `uv run python -m pytest -m slurm -q`.
  Expected: PASS (root still reads everything).
- [ ] **Step 5: Commit** `test(sandbox): sandbox account, partition and fake run command in the test cluster`

---

### Task 13: The sandbox simulation service (C3)

**Files:**
- Create: `compose_api/sandbox/service.py`
- Test: `tests/sandbox/test_service.py`

**Interfaces:**
- Consumes: `get_sandbox_ssh_service` (Task 12), `sandbox_job_script` and the path helpers (Task 11), `SandboxRequest`
  (Task 6)
- Produces:
  - `class SandboxSimulationService(SimulationServiceHpc)` with `__init__(self, ssh_provider: SSHProvider = get_sandbox_ssh_service)`.
  - `submit_sandbox_job(simulation: Simulation, experiment_id: str, correlation_id: str, *, disk_sha256: str, staged_on_store: bool) -> int`.
    It is a separate method, because adding a required argument to the inherited `submit_simulation_job` would break
    mypy's override check; that inherited method raises `NotImplementedError("use submit_sandbox_job")`. The workflow's
    time is `min(request.time_limit_minutes or slurm_time_limit_minutes, sandbox_max_time_limit_minutes)` minutes, which
    is `SandboxJob.wall_seconds` in seconds; SLURM's limit is longer (Task 11). The job's CPUs and memory are the
    profile's `job_cpus` and `job_memory_mib` (Task 6). Steps:
    1. Create `get_sandbox_run_dir(experiment_id)/input`.
    2. Upload the input, read locally (through `images.internal_path` when staged on the store), to
       `input/<job_name>.<suffix>`. It is the only file there: glue modules stay inside the submitted archive.
    3. Write `request.json` (`SandboxRequest`).
    4. Upload `sandbox_job_script(...)`, then `sbatch --parsable`.
  - `find_simulation_job` and `cancel_simulation_job` are inherited and run as the sandbox account.
  - `build_container` and `download_container` raise `NotImplementedError("sandbox runs never build or pull images")`.

- [ ] **Step 1: Write the failing test** (`@pytest.mark.slurm`, `sandbox_backend`, `simulation_request`): submitting
  returns a job id, the job finishes, and the run directory holds `output.tar`, `guest.log` and `result.json`, with
  `parse_result` valid. A `simulation` whose input is staged on the store is read through `internal_path`
  (unit-tested with a fake SSH provider recording uploads).
- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_service.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): submit runs as the sandbox account`

---

### Task 14: Dispatch by route, with sandbox limits (C3)

**Files:**
- Modify:
  - `compose_api/simulation/submission_worker.py`
  - `compose_api/simulation/scheduling.py` (`SANDBOX_QUEUE = "sandbox"`)
  - `compose_api/db/services/hpc_db.py`
  - `compose_api/dependencies.py` (construct `SandboxSimulationService` when `sandbox_configured`)
  - `compose_api/config.py` (no new fields)
- Test: `tests/simulation/test_submission_worker.py`, `tests/simulation/test_submission_scheduling.py`

**Interfaces:**
- Consumes: `SandboxSimulationService` (Task 13), `SandboxDatabaseService.admission/disk_for` (Task 4)
- Produces:
  - `SubmissionWorker.__init__(..., sandbox_service: SandboxSimulationService | None = None)`.
  - `dependencies.set_sandbox_simulation_service(x: SandboxSimulationService | None) -> None` and
    `get_sandbox_simulation_service() -> SandboxSimulationService | None` (the `global_*` pattern). `init_standalone`
    sets it when `sandbox_configured(get_settings())`.
  - `HPCDatabaseService.complete_submission(simulation_id, owner, slurmjobid, correlation_id, *, backend: str = "slurm")`:
    for `backend="sandbox"` it also sets `external_id=str(slurmjobid)`.
  - `SubmissionPolicy` gains `sandbox_max_active: int` and `sandbox_requester_cap: int`, from the settings of the same
    names. `queue_cap(SANDBOX_QUEUE) == sandbox_max_active`, and sandbox runs are not counted against `max_active`.
  - `Load` gains `sandbox_by_requester: Counter[str | None]`.
  - `claim_submissions(..., sandbox_requester_cap: int | None = None)`.

- [ ] **Step 1: Write the failing tests** (extend `FakeCluster` with `submit_sandbox_job`; pass a second
  `FakeCluster` as `sandbox_service`):

```python
async def test_a_sandbox_row_goes_to_the_sandbox_service_without_image_work(database_service, simulation_request, simulator, staging_dir, sandbox_open) -> None:
    sid = await _queue(database_service, simulation_request, route=Route.SANDBOX, queue="sandbox")
    ordinary, sandbox = FakeCluster(), FakeCluster()
    await _worker(database_service, ordinary, sandbox_service=sandbox).drain()
    assert ordinary.submitted == [] and len(sandbox.submitted) == 1
    run = await database_service.get_hpc_db().get_hpcrun_by_ref(sid, JobType.SIMULATION)
    assert run.backend == "sandbox" and run.external_id == str(run.slurmjobid)

async def test_queued_sandbox_rows_are_held_while_admission_is_stopped(...) -> None:  # Review Focus 3
    # admission stopped: drain() leaves the row REQUESTED (deferred), last_error mentions admission; reopen, drain → submitted

async def test_an_unknown_route_is_left_alone(...) -> None:  # set route='other' by SQL; no service called; row still requested
async def test_a_missing_disk_fails_the_run_with_a_reason(...) -> None:
```

In `test_submission_scheduling.py`:
- sandbox rows beyond `sandbox_max_active=1` wait;
- interactive rows still go when the sandbox queue is full;
- one requester beyond `sandbox_requester_cap=1` waits while another requester's row goes.

- [ ] **Step 2:** Run `uv run python -m pytest tests/simulation/test_submission_worker.py tests/simulation/test_submission_scheduling.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Implement `_advance_sandbox`:
  1. Admission stopped or the sandbox unconfigured: defer with `last_error` set.
  2. Recheck version usability and the disk (`PermanentSubmissionError` if gone).
  3. Move to SUBMITTING. Find, or `submit_sandbox_job(..., disk_sha256=disk.sha256)`. Record an API event
     `dispatch.sandbox` with the route reason, the glue digests and the disk digest (§6.12).
  4. `complete_submission(..., backend="sandbox")`.
  5. Remove staging.

  Route the main `_advance` by `submission.route`, and leave unknown routes unclaimed or deferred. Extend
  `select`/`submission_load`/`claim_submissions` for the sandbox queue.
- [ ] **Step 4:** Run. Expected: PASS, with existing worker and scheduling tests unchanged.
- [ ] **Step 5: Commit** `feat(sandbox): dispatch sandbox submissions with their own limits`

---

### Task 15: Cancel by backend (C3)

**Files:**
- Modify: `compose_api/simulation/handlers.py` (`cancel_simulation`), `compose_api/api/routers/simulations.py`
- Test: `tests/api/test_cancel.py`

**Interfaces:**
- Produces: `cancel_simulation(simulation_id, requested_by, database_service, simulation_service_slurm, *, sandbox_service: SandboxSimulationService | None = None)`:
  - A run with `backend == "sandbox"` is cancelled through `sandbox_service.cancel_simulation_job(slurmjobid)`.
  - A sandbox run whose submission is `collecting` raises
    `CancelRefusedError(f"Simulation {id} has already finished on SLURM; its results are being collected.")`.

- [ ] **Step 1: Write the failing tests:**
  - cancelling a running sandbox run calls the sandbox fake's `cancel_simulation_job` and never the ordinary one;
  - a sandbox run in `collecting` gets 409 with "already finished on SLURM" (Review Focus 4), and its submission state
    is unchanged;
  - a queued sandbox submission is withdrawn as today.
- [ ] **Step 2:** Run `uv run python -m pytest tests/api/test_cancel.py -v`. Expected: FAIL.
- [ ] **Step 3:** Branch on `hpc_run.backend` before the "no SLURM id" check (line 419). The router passes
  `get_sandbox_simulation_service()` (Task 14).
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): cancel sandbox runs as the sandbox account`

---

### Task 16: The sandbox poller (C4)

**Files:**
- Create: `compose_api/sandbox/poller.py`
- Modify:
  - `compose_api/db/services/hpc_db.py`
  - `compose_api/db/services/events_db.py` (`ingest_candidates` excludes `backend == "sandbox"`)
  - `compose_api/dependencies.py` (`job_monitor.register_backend("sandbox", SandboxPoller(...))` when configured)
- Test: `tests/sandbox/test_poller.py`, `tests/observability/` (the ingester test)

**Interfaces:**
- Produces:
  - `class SandboxPoller` with `__init__(self, database_service: DatabaseService, slurm_service: SlurmService)` and
    `async states(self, external_ids: list[str]) -> dict[str, SlurmJob]`. Pending and running states pass through.
    For a terminal SLURM state it calls `begin_collection` and returns that job with `job_state="RUNNING"`, so the
    generic writer changes nothing.
  - `HPCDatabaseService.begin_collection(external_id: str, slurm_state: str, slurm_exit_code: str | None, end_time: str | None) -> bool`: in one
    transaction, insert `sandbox_collection` (do nothing on conflict) and set the submission state to COLLECTING.

- [ ] **Step 1: Write the failing tests** (pattern: `tests/simulation/test_monitor_backends.py` with a fake
  `SlurmService`):
  - a sandbox run reported `COMPLETED` by sacct stays `RUNNING` in `hpcrun`, its submission is `collecting`, and
    `sandbox_collection.slurm_state == "COMPLETED"`;
  - `TIMEOUT` behaves the same, with `slurm_state == "TIMEOUT"`;
  - a `FAILED` job with exit code `66:0` stores `slurm_exit_code == "66:0"`;
  - a second poll does not duplicate anything;
  - `ingest_candidates()` never returns a sandbox run.
- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_poller.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Query through a `SlurmService(ssh_service=get_sandbox_ssh_service())` the way
  `JobMonitor._observe` queries SLURM runs.
- [ ] **Step 4:** Run, plus `tests/simulation/test_monitor_backends.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): hold a finished sandbox job for collection`

---

### Task 17: The collection steps (C4)

**Files:**
- Create: `compose_api/sandbox/collect.py`
- Test: `tests/sandbox/test_collect.py`

**Interfaces:**
- Produces:
  - `class CollectionError(Exception)`; `LINE_PREFIX = "sandbox collection: "`.
  - `@dataclass(frozen=True) AcceptedFile(path: str, size: int, sha256: str)`.
  - `class CollectionManifest(BaseModel)`: `files: list[AcceptedFile]`, `result: RunResult | None`,
    `results_zip_sha256: str | None`, `guest_log_bytes: int | None` (null for a file that isn't published).
  - `log_only` below means that SLURM's state for the job isn't `COMPLETED` (§6.9). Such a job may have left any of the
    three files behind, or none.
  - `def stage(run_dir: Path, scratch: Path, owner_uid: int, *, log_only: bool) -> None`: refuses a symlinked or
    non-directory `run_dir`, opens each file that is there with `O_NOFOLLOW`, requires a regular file owned by
    `owner_uid`, and enforces the contract's size limits. With `log_only`, any file may be missing and `output.tar` is not
    copied. Otherwise only `output.tar` may be missing; `validate` decides whether that is right.
  - `def validate(scratch: Path, *, max_bytes: int, max_file_bytes: int, max_members: int, log_only: bool) -> CollectionManifest`:
    parses `result.json` with `parse_result`, copies `guest.log` if there is one, and writes
    `scratch/accepted/.collection.json`. Then:
    - with `log_only`, or when `stopped` isn't `exited`, it never opens `output.tar` and accepts no output files;
    - otherwise it reads `output.tar` member by member without extracting, writes accepted files under
      `scratch/accepted/output/` and builds `scratch/accepted/results.zip`. A workflow that ended with an error is
      treated the same way, so its files are published too;
    - a missing `output.tar` after `exited` fails the collection. If `output_bytes` is above `max_bytes`, the reason is
      "the output is larger than the 512 MiB limit";
    - an invalid `result.json` fails the collection, or with `log_only` counts as missing.
  - `def copy(scratch: Path, experiment_dir: Path, run_dir: Path) -> None`: publishes exactly what `validate` accepted,
    through partial files plus renames, refuses paths outside `output/`, `results.zip`, `guest.log` and
    `.collection.json`, then removes `run_dir` without following links.
  - `def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int`: subcommands `fence`
    (reuses `artifact_extract.fence`), `stage`, `validate` and `copy`, with parameters from env (`RUN_DIR`, `SCRATCH`,
    `EXPERIMENT_DIR`, `OWNER_UID`, `LOG_ONLY`, limits). It prints `LINE_PREFIX + reason` on failure.

- [ ] **Step 1: Write the failing refusal matrix** (`tmp_path`, real tar files built with `tarfile`):

```python
@pytest.mark.parametrize("member,reason", [
    (_symlink("output/a", "/etc/passwd"), "output/a: links are not accepted"),
    (_hardlink("output/b", "output/a"), "output/b: links are not accepted"),
    (_fifo("output/f"), "output/f: only regular files and directories are accepted"),
    (_file("../escape", b""), "../escape: paths must stay under output/"),
    (_file("/abs", b""), "/abs: paths must stay under output/"),
    (_file("output/.hidden", b""), "output/.hidden: hidden names are not accepted directly under output/"),
    (_sparse("output/s"), "output/s: sparse files are not accepted"),
])
def test_validate_rejects_the_whole_archive(tmp_path: Path, member: tarfile.TarInfo, reason: str) -> None:
    scratch = _scratch(tmp_path, [_file("output/ok.csv", b"1"), member])
    with pytest.raises(CollectionError, match=re.escape(reason)):
        validate(scratch, max_bytes=MB, max_file_bytes=MB, max_members=10, log_only=False)
    assert not (scratch / "accepted").exists()

def test_hidden_names_inside_folders_are_accepted(tmp_path: Path) -> None: ...      # output/run.fenics/.zattrs (Zarr)

def test_case_collisions_and_duplicates_are_rejected(tmp_path: Path) -> None: ...   # output/A.csv + output/a.csv; Review Focus 5
def test_limits_name_the_limit(tmp_path: Path) -> None:                              # Review Focus 5
    with pytest.raises(CollectionError, match="output/big.bin is larger than the 10-byte per-file limit"): ...
def test_trailing_data_after_the_archive_is_rejected(tmp_path: Path) -> None: ...
def test_stage_refuses_a_symlinked_output_tar(tmp_path: Path) -> None: ...           # link to a file outside run_dir
def test_stage_refuses_a_symlinked_run_dir(tmp_path: Path) -> None: ...
def test_stage_refuses_a_file_owned_by_someone_else(tmp_path: Path) -> None: ...     # owner_uid=os.getuid()+1
def test_a_valid_archive_is_accepted_and_copy_publishes_it(tmp_path: Path) -> None:
    # manifest lists output/ok.csv with its size and sha256; results.zip contains exactly ok.csv; after copy the
    # experiment dir has output/ok.csv, results.zip, guest.log, .collection.json and run_dir is gone
def test_log_only_publishes_nothing_but_the_guest_log(tmp_path: Path) -> None: ...  # no output/, no results.zip
def test_log_only_accepts_missing_files(tmp_path: Path) -> None: ...                # each of the three, and all of them

@pytest.mark.parametrize("stopped", ["deadline", "cancelled", "killed"])
def test_a_run_that_did_not_finish_needs_no_archive(tmp_path: Path, stopped: str) -> None: ...  # guest.log only
def test_a_finished_run_without_an_archive_fails(tmp_path: Path) -> None: ...        # "output.tar is missing"
def test_output_over_the_limit_names_the_limit(tmp_path: Path) -> None: ...          # Review Focus 5
def test_a_failed_workflows_files_are_published(tmp_path: Path) -> None: ...         # exit_code=1: output/ and the log
```

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_collect.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Use `tarfile.open(mode="r|")` (stream) and check each `TarInfo` before reading its
  bytes. Check `TarInfo.sparse` as well as `isreg()`, because a sparse member counts as a regular file. Accept the
  member `output` itself. Limit the total unpacked size as well as the archive's. Use
  `os.open(..., O_RDONLY | O_NOFOLLOW)` with `os.fstat`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): stage, validate and copy a sandbox run's output`

---

### Task 18: Collectors: the Kubernetes Job and the local collector (C4)

**Files:**
- Create: `compose_api/sandbox/collectors.py`
- Test: `tests/sandbox/test_collectors.py`

**Interfaces:**
- Consumes: `collect.main` subcommands (Task 17); from `build_k8s`: `BuildSite`, `ARTIFACT_NETWORK_LABEL`,
  `ARTIFACT_NETWORK_NONE`, `ARTIFACT_PYTHON`, `K8sBuilds`, `k8s_builds()`
- Produces:
  - `def collection_job(name: str, site: BuildSite, *, run_dir: Path, experiment_dir: Path, owner_uid: int, image: str, max_bytes: int, log_only: bool) -> V1Job`:
    - init containers `fence`, `stage` and `validate`, main container `copy`, all running
      `[ARTIFACT_PYTHON, "-m", "compose_api.sandbox.collect", <step>]`;
    - `log_only` reaches `stage` and `validate` as `LOG_ONLY`;
    - `validate` and `fence` mount nothing but scratch; `stage` mounts the store read-only; `copy` mounts it read-write;
    - `automount_service_account_token=False`, no secret volumes, the pod label
      `{ARTIFACT_NETWORK_LABEL: ARTIFACT_NETWORK_NONE}`, every capability dropped, a read-only root filesystem,
      `run_as_user=site.run_as_uid`, `backoff_limit=0`.
  - `class CollectionState(StrEnum): RUNNING="running", COMPLETED="completed", FAILED="failed"`.
  - `class Collector(Protocol)`:
    - `async start(self, simulation_id: int, experiment_id: str, *, log_only: bool) -> str` (a handle);
    - `async state(self, handle: str) -> tuple[CollectionState, str | None]` (state and failure reason);
    - `async manifest(self, experiment_id: str) -> CollectionManifest`;
    - `async rehash(self, experiment_id: str, paths: list[str]) -> dict[str, tuple[int, str]]`.
  - `class K8sCollector(Collector)`: creates the Job through `k8s_builds().create`. `state` comes from
    `K8sBuilds.state`, and its reason from the failed step's `container_log` line starting `LINE_PREFIX`. `manifest`
    and `rehash` read `get_internal_experiment_dir` on the API mount; rehash reads files without parsing them.
  - `class LocalCollector(Collector)` (tests and dev only; refused in prod by Task 2's validator). It works over the
    service SSH identity:
    1. A remote check (`[ -d D ] && [ ! -L D ]`, regular non-link files, owner uid via `stat -c %u`), with `stage`'s
       rules for missing files.
    2. `scp_download` of the files that are there into a local scratch directory, then `collect.validate` locally.
    3. `scp_upload` of the accepted tree to `get_slurm_sim_experiment_dir`.
    4. Remote `rm -rf -- <run_dir>`.

    `rehash` uses remote `sha256sum` and `stat -c %s`.
  - `def collector_from_settings() -> Collector`.

- [ ] **Step 1: Write the failing tests** (pattern: `tests/simulation/test_convert_job.py`'s `SITE`/`_steps`):

```python
def test_the_parsing_step_mounts_nothing_but_scratch_and_nothing_has_a_token_or_network() -> None:
    job = collection_job("collect-1", SITE, run_dir=RUN, experiment_dir=EXP, owner_uid=30001, image=IMG, max_bytes=CAP,
                         log_only=False)
    steps = _steps(job)
    assert [m.name for m in steps["validate"].volume_mounts] == ["scratch"]
    assert [m.name for m in steps["fence"].volume_mounts or []] == []
    assert next(m for m in steps["stage"].volume_mounts if m.name == "shared").read_only is True
    pod = job.spec.template
    assert pod.spec.automount_service_account_token is False
    assert pod.metadata.labels[ARTIFACT_NETWORK_LABEL] == ARTIFACT_NETWORK_NONE
    assert not any(v.secret for v in pod.spec.volumes)
    assert all(c.security_context.capabilities.drop == ["ALL"] for c in steps.values())
```

Add `K8sCollector.state` with a fake `K8sBuilds`: a failed `validate` log line becomes the reason.

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_collectors.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): collection Job without secrets, and a local collector for tests`

---

### Task 19: Collect, publish and finish sandbox runs (C4)

**Files:**
- Create: `compose_api/sandbox/publish.py`
- Modify: `compose_api/simulation/submission_worker.py`, `compose_api/db/services/hpc_db.py`
- Test: `tests/sandbox/test_publish.py`, `tests/sandbox/test_end_to_end.py`

**Interfaces:**
- Consumes: `Collector` (Task 18), `SandboxCollection` (Task 4), `begin_collection` (Task 16),
  `DatasetsDatabaseService.register(simulation_id, hpcrun_id, records: list[ArtifactRecord]) -> int`,
  `record_api_event(database_service, run, event, payload, level=...)`
- Produces:
  - `def final_status(slurm_state: str, slurm_exit_code: str | None, result: RunResult | None, published: bool) -> tuple[JobStatus, str | None]`.
    For a job SLURM reports `FAILED` with one of the contract's exit codes, the reason says what that code means.
  - `async def publish(database_service: DatabaseService, collector: Collector, submission: Submission, run: HpcRun) -> tuple[JobStatus, str | None]`.
  - `HPCDatabaseService.claim_collections(owner: str, lease_seconds: int, limit: int) -> list[Submission]`.
  - `HPCDatabaseService.finish_collection(simulation_id: int, owner: str, status: JobStatus, reason: str | None) -> bool`:
    sets the run's status, end time and error message, and moves the submission state to SUBMITTED.
  - `async def sweep_raw_runs(ssh: SSHService, root: Path, days: int) -> None`: run at most hourly by the worker
    through the service identity. It runs
    `find <root>/runs -mindepth 1 -maxdepth 1 -type d -mtime +<days> -exec rm -rf -- {} +` (no `-L`, so links are
    never followed) (§6.6).
  - Retrieval audit (§6.12): `results.get_results`, `datasets.get_dataset_content` and `datasets.get_dataset_file` log
    `sandbox.retrieved simulation=<id> caller=<describe_caller>` for simulations labelled `execution=sandbox`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("slurm,code,result,published,expected", [
    ("COMPLETED", "0:0", OK_RESULT, True, (JobStatus.COMPLETED, None)),
    ("COMPLETED", "0:0", OK_RESULT, False, (JobStatus.FAILED, "results could not be published")),
    ("FAILED", "1:0", OK_RESULT, True, (JobStatus.FAILED, "SLURM reported the job FAILED")),      # result.json cannot override SLURM
    ("FAILED", "64:0", None, True, (JobStatus.FAILED, "the sandbox node has another version of the launch helper contract")),
    ("FAILED", "65:0", None, True, (JobStatus.FAILED, "the sandbox refused the run")),
    ("FAILED", "66:0", None, True, (JobStatus.FAILED, "the sandbox node failed")),
    ("FAILED", "67:0", OK_RESULT, True, (JobStatus.FAILED, "the sandbox node could not clean up after the run")),
    ("TIMEOUT", "0:15", None, False, (JobStatus.TIMEOUT, None)),
    ("TIMEOUT", "0:0", OK_RESULT.model_copy(update={"stopped": "cancelled"}), True, (JobStatus.TIMEOUT, None)),
    ("CANCELLED", "0:15", None, False, (JobStatus.CANCELLED, None)),
    ("OUT_OF_MEMORY", "0:125", None, False, (JobStatus.OUT_OF_MEMORY, None)),
    ("COMPLETED", "0:0", OK_RESULT.model_copy(update={"stopped": "deadline"}), True, (JobStatus.TIMEOUT, None)),
    ("COMPLETED", "0:0", OK_RESULT.model_copy(update={"stopped": "killed", "out_of_memory": True}), True, (JobStatus.OUT_OF_MEMORY, None)),
    ("COMPLETED", "0:0", OK_RESULT.model_copy(update={"exit_code": 137, "out_of_memory": True}), True, (JobStatus.OUT_OF_MEMORY, None)),
    ("COMPLETED", "0:0", OK_RESULT.model_copy(update={"stopped": "killed"}), True, (JobStatus.FAILED, "the sandbox VM stopped unexpectedly")),
    ("COMPLETED", "0:0", OK_RESULT.model_copy(update={"exit_code": 1}), True, (JobStatus.FAILED, "the workflow exited with code 1")),
    ("COMPLETED", "0:0", None, False, (JobStatus.FAILED, "the sandbox returned no valid result.json")),
])
def test_final_status(slurm, code, result, published, expected) -> None:
    assert final_status(slurm, code, result, published) == expected
```

`publish` tests, with a fake `Collector`:
- a manifest whose rehash differs fails the run with "published files do not match the collection manifest" and
  registers no datasets;
- a valid manifest registers one dataset per output file plus `results.zip`, the input (attributes include
  `glue: {"units": "…"}`), and `guest.log` (kind `log`, display name "Guest log (produced inside the sandbox)").
  It records `job.start`, `job.end` and `artifact.written` API events;
- a manifest with no output files registers only the input and, if there is one, `guest.log`.

`test_end_to_end.py` (`@pytest.mark.slurm`; `sandbox_backend`, `database_service`, `http_api_client`, admission open,
a READY disk):
- submit a glue OMEX through `/simulation/run` as a permitted principal, then drain the worker and poll the monitor
  until the status is final;
- the status is `completed`, `GET /simulation/results/file` returns a zip containing `results_fake.pber`, and the
  run's labels include `execution=sandbox`;
- with `/data/fake-sandbox-behavior` set to `symlink-output`, `bad-tar`, `oversize`, `too-large`, `refuse` or
  `forged-result`, the run is `failed` with the matching reason and no `results.zip` exists (Review Focus 5);
- with `fail`, the run is `failed` and its output files and `guest.log` are published;
- with `hang` and a 1-minute limit, the run is `timeout` soon after the minute, and only `guest.log` is published;
- with `hang` and a cancel, the run is `cancelled`, and only `guest.log` is published.

Also test: `sweep_raw_runs` sends exactly that `find` command (fake SSH), and a sandbox results download logs the
retrieval line (`caplog`).

- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_publish.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement:
  - `run_once` also claims collections up to the free slots. `_collect` starts the collector if there is no handle,
    with `log_only=slurm_state != "COMPLETED"`, and stores the handle with `set_collector_handle`. While the collector is
    running it releases and defers. If the collector fails, a job SLURM completed finishes FAILED with the collector's
    reason, and any other job keeps the status `final_status` gives it, so a cancelled run stays cancelled. On success it
    calls `publish`, then `finish_collection`.
  - `publish` rehashes and compares, registers datasets, records events, and computes `final_status` from
    `sandbox_collection.slurm_state`, its `slurm_exit_code` and `manifest.result`.
- [ ] **Step 4:** Run `uv run python -m pytest tests/sandbox/ -v` (the end-to-end test needs Docker). Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): collect, verify and publish sandbox results`

---

### Task 20: Prepare VM disks (C5)

**Files:**
- Create: `compose_api/sandbox/disks.py`
- Modify: `compose_api/api/routers/sandbox.py`, `compose_api/simulation/job_monitor.py` or the k8s completion path
  (whichever marks k8s build runs finished), the CLI, then `make clients`
- Test: `tests/sandbox/test_disks.py`, `tests/api/test_sandbox_routes.py`, `tests/client/test_cli.py`

**Interfaces:**
- Produces:
  - `def disk_job(name: str, site: BuildSite, *, sif: Path, disks_dir: Path) -> V1Job`: unprivileged, no token, no
    secrets, in `settings.build_k8s_image`, with an accounts file mounted as the artifact Job does
    (`build_k8s.ACCOUNTS_FILE`), because `apptainer` fails for a user id that has no account. It runs the recipe below,
    then `sha256sum`, then copies to `<disks_dir>/<sha256>.ext4` (mode 0644) through a partial file and a rename, and
    prints `sandbox disk: <sha256> <bytes>`.
  - `def write_approved_list(path: Path, digests: list[str]) -> None`: atomic (temp file plus rename), mode 0644, JSON
    `{"contract": 1, "digests": [...]}`.
  - `POST /sandbox/disks`, operation `prepare-sandbox-disk`, body `DiskRequest(environment: str, number: int)`,
    environment admins only. It refuses a version that is not READY, a builder, prebuilt or private-repository
    version, or one with no SIF, with 409. It starts the Job (`start_disk`) and returns `SandboxDisk`.
  - When the Job completes: `finish_disk`, then `write_approved_list(get_internal_sandbox_root()/"disks"/"approved.json", await approved_digests())`.
  - CLI `compose-api sandbox disks prepare <environment> <number>`.

The recipe, which makes the disk the contract describes:

```bash
set -euo pipefail
cd /scratch
# A SIF starts with its own header, so unsquashfs needs the filesystem's offset.
offset=$(apptainer sif list "$SIF" | awk -F'|' '/Squashfs/ { split($4, range, "-"); print range[1] + 0 }')
unsquashfs -q -n -o "$offset" -d root "$SIF"
mkdir -p root/experiment   # nothing can be added to a read-only disk later
# In MiB: every entry rounded up to 4 KiB plus another 4 KiB, then 15%, then 256 MiB, rounded up to 16 MiB.
size=$(find root -xdev -printf '%s\n' | awk '{ s += int(($1 + 4095) / 4096) * 4096 + 4096 }
  END { printf "%d", int((s * 1.15 / 1048576 + 256 + 15) / 16) * 16 }')
mkfs.ext4 -q -F -L compose-env -O ^has_journal -E root_owner=0:0,nodiscard -d root disk.ext4 "${size}M"
```

An image made almost entirely of tiny files can run out of inodes. Then `mkfs.ext4` fails, so the Job fails and no disk
is approved.

- [ ] **Step 1: Write the failing tests:**
  - job spec security as in Task 18, and the accounts file is mounted;
  - the recipe, run in the build image as a user that isn't root on a small SIF, makes a disk that passes `e2fsck -fn`,
    is labelled `compose-env` and has `/experiment` (skipped without Docker);
  - `write_approved_list` writes 0644 JSON atomically, leaving no temp file behind on success;
  - the route returns 403 for non-admins and 409 for a retired version, and records `preparing` with the job name for
    a READY version (fake `k8s_builds`);
  - parsing the Job's last log line marks the disk READY and rewrites the approved list;
  - the CLI test.
- [ ] **Step 2:** Run `uv run python -m pytest tests/sandbox/test_disks.py tests/api/test_sandbox_routes.py -v`.
  Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/client/test_cli.py`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(sandbox): prepare and approve VM disks for environment versions`

---

### Task 21: Web app and the published user contract (C6)

**Files:**
- Modify:
  - `webapp/app/pages/simulations/[id].vue`
  - `webapp/app/components/StatusBadge.vue` (show `collecting` as "Collecting results")
  - `webapp/app/composables/useSubmitRun.ts` (`RunOptions.execution?: 'sandbox'`)
  - `webapp/app/pages/simulations/new.vue`, `webapp/app/pages/composites/new.vue`
  - `webapp/app/utils/admin.ts` (`SUBMIT_UNTRUSTED = 'simulations:submit-untrusted'`, `canSubmitUntrusted(capabilities)`)
- Create: `webapp/app/components/SandboxNotice.vue`, `docs/sandbox/sandbox-run-contract.md` (the user-facing page, §6.11)
- Test: the web app's unit tests next to each changed component

**Interfaces:**
- Consumes: labels `execution` and `execution_reason` (Task 9), `SubmissionState.COLLECTING` (Task 16), response
  `metadata` (Task 9)

- [ ] **Step 1: Write the failing component tests:**
  - `SandboxNotice` renders "Ran in the sandbox: glue.units is your own code" from labels;
  - `StatusBadge` with `submission.state = "collecting"` shows "Collecting results";
  - the submit pages show the "Run in the sandbox" option only when `canSubmitUntrusted`, and after submitting they
    show the returned `execution_reason`;
  - rerunning a sandbox run passes its recorded `environment_version`.
- [ ] **Step 2:** Run `make webapp-check`. Expected: FAIL.
- [ ] **Step 3:** Implement. Write `docs/sandbox/sandbox-run-contract.md`: no network, private scratch, the profile's
  CPUs and memory, the time limit, the 64 MiB upload limit, output and log limits, private results, no live events, and
  glue rules (§6.3). Say what is published when a run doesn't succeed: files and log after an error, only the log after
  a time limit or a cancel.
- [ ] **Step 4:** Run `make webapp-check`. Expected: PASS. Take screenshots for the PR.
- [ ] **Step 5: Commit** `feat(webapp): show sandbox runs, their reason and collection`

---

## Order and parallelism

```
1 ─┬─ 2 ─ 3 ─ 4 ─ 5
   │        └──── 6 ─ 7 ─ 8 ─ 9 ─┬─ 11 ─ 12 ─ 13 ─ 14 ─ 15
   │                             │                 └─ 16 ─ 17 ─ 18 ─ 19 ─ 20
   └─ 10 (independent)           └──────────────────────────────────── 21 (after 9, 16, 19)
```

The trial (§8) needs every task here, plus the host track's H1 and H2. Its glue step also needs Task 10 and a
contract-3 `registry_env` version built and prepared with Task 20.
