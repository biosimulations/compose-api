import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings

# One exact https origin: a lower-case host and an optional port, and nothing else. A CSP source list is split on
# spaces and `;`, so anything looser (a space, `;`, a quote, a wildcard) could name more than the one host.
DOCUMENT_ORIGIN = re.compile(
    r"https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:(?P<port>[1-9][0-9]{0,4}))?"
)

KV_DRIVER = Literal["file", "s3", "gcs"]
TS_DRIVER = Literal["zarr", "n5", "zarr3"]

# Every verified caller holds DEFAULT_ROLE (compose_api/authentication.py, which re-exports it); an anonymous caller
# has no principal and so no role. It is the tenant-wide Auth0 role "user" owned by auth0-pulumi/biosim-platform
# (roles.py: biosim_user_role) -- keep the spelling in step. Defined here so Settings can refuse it as admin_role.
DEFAULT_ROLE = "user"

# -- load dev env -- #
REPO_ROOT = os.path.dirname(os.path.dirname(__file__))
DEV_ENV_PATH = os.path.join(REPO_ROOT, "assets", "dev", "config", ".dev_env")
load_dotenv(DEV_ENV_PATH)  # NOTE: create an env config at this filepath if dev

ENV_CONFIG_ENV_FILE = "CONFIG_ENV_FILE"
ENV_SECRET_ENV_FILE = "SECRET_ENV_FILE"  # noqa: S105 Possible hardcoded password assigned to: "ENV_SECRET_ENV_FILE"

if os.getenv(ENV_CONFIG_ENV_FILE) is not None and os.path.exists(str(os.getenv(ENV_CONFIG_ENV_FILE))):
    load_dotenv(os.getenv(ENV_CONFIG_ENV_FILE))

if os.getenv(ENV_SECRET_ENV_FILE) is not None and os.path.exists(str(os.getenv(ENV_SECRET_ENV_FILE))):
    load_dotenv(os.getenv(ENV_SECRET_ENV_FILE))


#: A private build's conversion Job keeps its scratch (the archive, apptainer's temporary and cache files and the SIF)
#: in an emptyDir of this many times `builder_artifact_max_bytes`; kubelet evicts a pod past it. Measured on 15 Dec 2026
#: with v2ecoli's real image (3.61 GiB of layers): a peak of 3.0 times a classic `docker save` archive, and 7 times one
#: whose layers are compressed (docs/plan-builder-versions.md, "Sizing").
SCRATCH_CAP_FACTOR = 4


class BuilderRoleRepository(BaseModel):
    """A private builder repository, for one access role's entries (docs/plan-builder-versions.md, "Private entries"):
    named and identified as `builder_repository` is; its workflow, the approved commits of it, the audience and the
    App are the public builder repository's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str  # the access role whose entries it builds
    repository: str  # owner/name
    repository_id: str
    owner_id: str


class Settings(BaseSettings):
    storage_bucket: str = "files.biosimulations.dev"
    storage_endpoint_url: str = "https://storage.googleapis.com"
    storage_region: str = "us-east4"
    storage_tensorstore_driver: TS_DRIVER = "zarr3"
    storage_tensorstore_kvstore_driver: KV_DRIVER = "gcs"

    temporal_service_url: str = "localhost:7233"

    storage_local_cache_dir: str = "./local_cache"

    storage_gcs_credentials_file: str = ""

    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_database: str = "biosimulations"
    mongodb_collection_omex: str = "BiosimOmex"
    mongodb_collection_sims: str = "BiosimSims"
    mongodb_collection_compare: str = "BiosimCompare"

    postgres_user: str = "<USER>"
    postgres_password: str = ""
    postgres_database: str = "compose_api"
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_pool_size: int = 10  # number of connections in the pool
    postgres_max_overflow: int = 5  # maximum number of connections that can be created beyond the pool size
    postgres_pool_timeout: int = 30  # timeout for acquiring a connection from the pool in seconds
    postgres_pool_recycle: int = 1800  # recycle connections every seconds

    slurm_submit_host: str = ""
    slurm_submit_port: int = 22
    slurm_submit_user: str = ""
    slurm_submit_key_path: str = ""
    slurm_submit_known_hosts: str | None = None
    slurm_partition: str = ""
    slurm_node_list: str = ""  # comma-separated list of nodes, e.g., "node1,node2"
    slurm_build_node: str = ""
    # Where containers are built (compose_api/simulation/build_k8s.py): "slurm" (a fakeroot build on
    # slurm_build_node) or "k8s" (a Kubernetes Job in build_k8s_namespace, the image placed on the shared filesystem
    # through build_k8s_pvc_claim, mounted at build_k8s_pvc_mount_path: the path the SLURM nodes read it at).
    build_backend: str = "slurm"
    build_k8s_namespace: str = ""
    build_k8s_image: str = "ghcr.io/apptainer/apptainer:1.3.6"
    build_k8s_pvc_claim: str = ""
    build_k8s_pvc_mount_path: str = ""
    build_k8s_pvc_sub_path: str = ""
    build_k8s_run_as_uid: int = 0
    build_k8s_run_as_gid: int = 0
    build_k8s_supplemental_groups: str = ""
    build_k8s_timeout_seconds: int = 7200
    build_k8s_ephemeral_storage: str = "20Gi"  # requested for a build's scratch volume ("" requests none)
    # The GitHub App that reads private repositories for lock and build Jobs (environments/source_credentials.py):
    # its id, and its key, mounted from the Secret `github-app`. Without an id, a private repository's version is
    # refused before anything is recorded.
    github_app_id: str = ""
    github_app_key_file: str = "/run/secrets/github-app/private-key.pem"
    slurm_qos: str = ""
    batch_slurm_qos: str = ""
    batch_slurm_partition: str = ""
    # How long a run may simulate (`interval_time`), and how long its SLURM job may take. A run may simulate up to
    # max_interval_time; a caller holding long_run_role (any signed-in caller while it is empty) up to
    # max_long_run_interval_time. A job gets slurm_time_limit_minutes; a run past max_interval_time gets that limit
    # scaled by its interval, up to slurm_max_time_limit_minutes, which must stay within the partition's and the QOS's
    # own maximum. With no fair-share scheduler, long runs from anyone could fill the cluster: deployments name a role.
    # Each is positive and finite: 0 would divide by zero (an interval cap) or mean no limit at all to sbatch (a time).
    max_interval_time: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 1000.0
    max_long_run_interval_time: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 1000.0
    slurm_time_limit_minutes: Annotated[int, Field(gt=0)] = 30
    slurm_max_time_limit_minutes: Annotated[int, Field(gt=0)] = 30
    long_run_role: str = ""
    # How often a run in a composed environment writes its results so far (environments/runner.py), so a run stopped at
    # its time limit, cancelled, or killed for its memory keeps them; 0 writes nothing until the run finishes. Images
    # with their own runner (prebuilt environments) ignore it.
    checkpoint_seconds: Annotated[int, Field(ge=0)] = 0

    simulation_store_base_path: str = ""
    hpc_sim_config_file: str = "publish.json"

    dev_mode: str = "0"
    app_dir: str = f"{REPO_ROOT}/app"
    assets_dir: str = f"{REPO_ROOT}/assets"
    marimo_api_server: str = ""

    # Should mount to /projects/CRBM/compose_api externally
    internal_mount_dir: str = "/mnt/projects/CRBM/compose_api"
    namespace: str = "test"
    containers_output_dir: str = "/experiment/output"
    # The Python of the separate environment process-bigraph-lang is installed in (sedml/pblang-requirements.txt):
    # it needs bigraph-schema 1.6, this service's environment has 1.8 (for the runner's tests), so SED-ML translation
    # runs its CLI there
    # (docs/plan-sedml.md, phase 3). `make pblang` makes .pblang/ in a checkout; the API image builds the same at /app.
    pblang_python: str = f"{REPO_ROOT}/.pblang/bin/python"
    # Archives fetched from BioModels and biosimulations.org (sedml/sources.py), by id and upstream revision.
    sources_cache_dir: str = f"{REPO_ROOT}/scratch/sources"
    container_service: str = "APPTAINER"

    # Repository holding the prebuilt simulator images, without a tag; the tag is the
    # SimulatorVersion's container_def_hash. This was hardcoded to a personal Docker Hub
    # account belonging to someone who has since left, which is why it is configuration
    # now. No image is published at the default yet: until one is, every run takes the
    # build fallback in handlers._download_or_build_container, which is the intended
    # behaviour when a download fails, not an error.
    simulator_image_repository: str = "ghcr.io/biosimulations/registry_env"

    # What /simulation/run does with a process address the registry manifest does not allow
    # (compose_api/registry/manifest.yaml). "enforce" rejects the submission with a 400; "warn" logs and runs it,
    # as an escape hatch if enforcement turns out to block a real user. Unsafe addresses -- non-local protocols
    # and the arbitrary-import `local:!` form -- are rejected under either policy.
    address_policy: Literal["enforce", "warn"] = "enforce"

    # Submission supervision (#238). The task submitting a simulation (fetching or building its container, then
    # sbatch) heartbeats on the simulation; the job monitor fails one whose heartbeat is older than
    # submission_stale_seconds, since its task is gone (an API restart). A task running longer than
    # submission_timeout_seconds is cancelled and fails the simulation; a first container build can take an hour.
    submission_stale_seconds: int = 300
    submission_timeout_seconds: int = 4 * 3600
    # The durable submission queue (docs/plan-durable-submission.md). A run is staged and recorded as `requested`;
    # the submission worker leases due rows (a lost worker's lease expires and another resumes the row), retries a
    # transient failure with backoff up to submission_max_attempts, and works on up to submission_worker_concurrency
    # rows at once. Where the store is not mounted (development, tests), files are staged in submission_staging_dir.
    submission_lease_seconds: int = 120
    submission_max_attempts: int = 6
    submission_worker_concurrency: int = 8
    submission_poll_seconds: float = 5.0
    submission_staging_dir: str = os.path.join(tempfile.gettempdir(), "compose-api-staging")
    # The worker's caps (compose_api/simulation/scheduling.py): runs on SLURM (or about to be) at once, the share of
    # that one non-interactive queue (a suite run) may take, one requester's interactive runs at once, and runs making
    # an image ready at once. A run over a cap waits submission_defer_seconds and is looked at again. The vcell
    # partition (5 nodes x 128 CPUs, 2026-10-22) is shared with VCell itself, and its QOS sets no job limit, so these
    # caps are what keep a large suite, or one person's many runs, polite. A requester is the signed-in subject
    # (`requested_by`); every anonymous run counts as one requester. Unset, there is no per-requester cap, only the
    # overall one. A requester's count includes the runs a worker holds on their way to sbatch; the overall and queue
    # caps count only runs submitting or on SLURM, so those held runs (at most submission_worker_concurrency per
    # worker) can pass them briefly.
    submission_max_active_jobs: int = 100
    submission_max_active_per_requester: Annotated[int, Field(gt=0)] | None = None
    submission_queue_share: float = 0.5
    submission_max_preparing: int = 8
    submission_defer_seconds: int = 10
    # The verify oracle (docs/plan-verify-oracle.md, V2/V3): biosim's /verify API, the BioSimulators simulators a
    # verification asks for, and the pace. biosim allows 5 workflow starts a minute anonymously (30 authenticated,
    # D6), shared with every other caller from our address, so the worker stays under it; a 429 still defers by its
    # Retry-After. A submitted verification is polled every verify_poll_seconds until it finishes or
    # verify_deadline_seconds pass.
    biosim_api_url: str = "https://api.biosim.biosimulations.org"
    verify_simulators: list[str] = ["amici", "copasi", "pysces", "tellurium", "vcell"]
    verify_per_minute: float = 4.0
    verify_poll_seconds: int = 30
    # Six hours: on 2026-10-22 a 96-archive triage left 34 workflows IN_PROGRESS well past an hour on biosim's
    # shared queue. Asking to verify again resumes one that ran out of time (verifications.queue).
    verify_deadline_seconds: int = 6 * 3600
    # How often the API checks every simulator's SIF against the store and adopts unrecorded ones
    # (compose_api/simulation/images.py); the first pass runs at startup.
    image_verify_interval_seconds: int = 3600

    # Auth0 access-token verification (compose_api/authentication.py). Neither is a secret. While either is
    # empty no token can be verified: anonymous requests still work and any supplied bearer token gets a 401.
    auth0_domain: str = ""  # e.g. dev-bu7yo7484tyxu6a1.us.auth0.com -- no scheme, no trailing slash
    auth0_audience: str = ""  # the Auth0 API Identifier, exactly as shown in the dashboard
    # The web UI's Auth0 Single Page Application (compose_api/api/webapp.py). Not a secret: an SPA has none. The UI
    # offers login only when this and both values above are set; it must be allowed to request auth0_audience.
    auth0_spa_client_id: str = ""
    # Role name granting read access to every private simulation (compose_api/authorization.py). Empty disables
    # the admin bypass so the tenant-wide `admin` role does not automatically read private compose-api simulations.
    # DEFAULT_ROLE is refused: every signed-in caller holds it, so it would let anyone read every private simulation.
    admin_role: str = ""
    # Role name allowed to create, refresh, set the default of and retire environment versions
    # (docs/plan-environment-versions.md, "Authorization"). Empty disables those actions; runs still build and use an
    # environment's versions. DEFAULT_ROLE is refused, as for admin_role.
    environment_admin_role: str = ""
    # Role name allowed to mark, edit and clear a suite's known problems (docs/plan-known-problems.md, K6). Empty
    # disables those actions; suite runs still read every problem. DEFAULT_ROLE is refused, as for admin_role.
    suite_curator_role: str = ""
    # Role name allowed to make versions of their own commits, runnable by them alone until an environment
    # administrator makes one the default (docs/plan-builder-versions.md, B1): for now, a user version of a prebuilt
    # environment that declares `user_builds`, an image its own repository's CI built from a commit, as the image's
    # signed build provenance proves (compose_api/environments/provenance.py; docs/plan-environment-versions.md, "User
    # versions"). Environment administrators may too. Empty keeps making versions to administrators, as before;
    # versions already made stay as they are. DEFAULT_ROLE is refused: it would vet no one.
    environment_builder_role: str = ""
    # How many of one caller's user versions may be building at once: each is an image to pull and convert
    user_versions_building_max: Annotated[int, Field(gt=0)] = 2
    # The builder repository (docs/plan-builder-versions.md, B3, B5): a builder version is built by its workflow on
    # GitHub's runners, and the service takes only its trusted jobs' word, by their GitHub Actions OIDC tokens: from
    # this repository and owner, by id (so a repository that later takes the name is not it), from `builder_workflow`
    # (directly under .github/workflows/, as GitHub requires) at main, at a commit an administrator approved
    # (`builder_workflow_shas`, full SHAs, comma-separated), addressed to `builder_audience` (this service's URL) plus
    # the endpoint. Tokens name the repository as GitHub spells it, so `builder_repository` must match it, case too;
    # after a rename or a transfer (a new owner id) these settings change with it, or every token is refused. The
    # service starts the workflow through `builder_app_id`'s GitHub App, installed on the builder repository alone (an
    # App's `actions: write` reaches every workflow of every repository it is installed on), its key mounted from the
    # Secret `builder-app`; not the App that reads private repositories. Empty: no builder versions.
    builder_repository: str = ""  # owner/name
    builder_repository_id: str = ""
    builder_repository_owner_id: str = ""
    builder_workflow: str = ".github/workflows/build.yml"
    builder_workflow_shas: str = ""
    builder_audience: str = ""
    builder_app_id: str = ""
    builder_app_key_file: str = "/run/secrets/builder-app/private-key.pem"
    # One private builder repository per access role, for builder versions of that role's private entries
    # (docs/plan-builder-versions.md, "Private entries"), as a JSON list of {role, repository, repository_id,
    # owner_id}: each its own repository, by name and ids as `builder_repository` is, in any organization the builder
    # App is installed on (its own owner id; docs/plan-builder-versions.md says how to move them). Each runs the
    # builder workflow at a commit the public one approved, under one audience,
    # started by the same App, so `builder_repository` must be set too; its tokens must also say it is private. Empty
    # (`[]`), the default: a builder version of a private entry is refused, as before.
    builder_role_repositories: list[BuilderRoleRepository] = []
    # A builder version whose run has not reported fails once GitHub says the run ended or was re-run (asked every
    # `builder_watch_interval_seconds`, when a builder version left `building` by a restart is also pulled again), and
    # in any case `builder_run_deadline_seconds` after the version was made: long past any build, for a run GitHub
    # never ends, or a GitHub that cannot be asked.
    builder_watch_interval_seconds: Annotated[int, Field(gt=0)] = 300
    builder_run_deadline_seconds: Annotated[int, Field(gt=0)] = 24 * 3600
    # The largest image a private build may report (bytes: its image.tar), refused before any download. The
    # conversion's scratch volume is SCRATCH_CAP_FACTOR times this: the archive, apptainer's temporary and cache files
    # and the SIF. Kubelet evicts a pod that writes past it; it is not a quota, and the pod's own ephemeral-storage
    # limit (build_k8s_ephemeral_storage) must hold it. A role's builds need a cap above their images: v2ecoli's, the
    # first, is 3.61 GiB, so the deployment sets one (kustomize/overlays/compose-api-rke/artifacts.env).
    builder_artifact_max_bytes: Annotated[int, Field(gt=0)] = 2 * 1024**3
    # The compose-api image, at the tag the API runs, whose standard-library-only module
    # (`python -m compose_api.environments.artifact_extract`) is the artifact Job's fence and extract steps: already
    # trusted and pulled in the namespace.
    build_k8s_artifact_image: str = ""
    # the ConfigMap whose ``passwd`` key names the service uid for the artifact Jobs (apptainer needs that entry)
    build_k8s_accounts_configmap: str = ""
    # The minutes a calendar month's builds in the access roles' private builder repositories may spend together, on
    # the minutes their organization's plan gives private repositories (GitHub Free: 2,000 a month, shared with every
    # other private repository there; past them a run is billed or refused). Each run counts at its longest (the sum of
    # its workflow's jobs' timeout-minutes) until its jobs' minutes are measured, so a run never takes the month past
    # this: a request that could is refused (429). Set it well below the plan's minutes, leaving the organization's
    # other private repositories theirs.
    builder_private_minutes_max: Annotated[int, Field(gt=0)] = 1000

    # The static web UI build served at /ui (webapp/, `npm run generate`). Absent: the API runs without a UI.
    webapp_dist_dir: str = f"{REPO_ROOT}/webapp/.output/public"
    # Enforce the UI's Content-Security-Policy (compose_api/api/webapp.py) instead of only reporting violations to
    # /webapp/csp-report. Production turns it on (kustomize/config/compose-api-rke/api.env).
    webapp_csp_enforce: bool = False
    # Origins the UI's run page may fetch a published study's re-run document from (webapp/app/utils/rerun.ts;
    # docs/webapp.md, "Re-run links"). They are added to the policy's connect-src, which otherwise allows only the
    # UI's own origin and the Auth0 tenant. Exact `https://host` origins, as a JSON list (`[]` for none, so a re-run
    # link's document cannot be fetched). connect-src is one way out for a script's data (img-src already allows any
    # https host), so this is not the control against exfiltration; it is kept to named hosts so the page's
    # own fetches stay inside what the project hosts.
    webapp_document_origins: list[str] = []

    @model_validator(mode="after")
    def _run_limits_are_ordered(self) -> Self:
        # Fails at startup rather than giving signed-in callers, or long runs, less than everyone else gets.
        if self.max_long_run_interval_time < self.max_interval_time:
            raise ValueError("MAX_LONG_RUN_INTERVAL_TIME must not be below MAX_INTERVAL_TIME")
        if self.slurm_max_time_limit_minutes < self.slurm_time_limit_minutes:
            raise ValueError("SLURM_MAX_TIME_LIMIT_MINUTES must not be below SLURM_TIME_LIMIT_MINUTES")
        return self

    @model_validator(mode="after")
    def _builder_repository_is_whole(self) -> Self:
        # Fails at startup rather than taking a word it cannot check: a builder repository with no id, no approved
        # workflow commit or no audience would match any run, or none; and rather than leave builder versions off
        # without a word when the repository's name is what is missing (or misspelled).
        others = (
            "builder_repository_id",
            "builder_repository_owner_id",
            "builder_workflow_shas",
            "builder_audience",
            "builder_app_id",
            "builder_app_key_file",
        )
        if not self.builder_repository:
            given = [
                name.upper()
                for name in (*others, "builder_workflow", "builder_role_repositories")
                if getattr(self, name) != type(self).model_fields[name].default
            ]
            if given:
                raise ValueError(f"{', '.join(given)} given without BUILDER_REPOSITORY")
            return self
        missing = [name.upper() for name in others if not str(getattr(self, name)).strip()]
        if missing:
            raise ValueError(f"BUILDER_REPOSITORY is set, so {', '.join(missing)} must be too")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.builder_repository, flags=re.ASCII):
            raise ValueError("BUILDER_REPOSITORY is owner/name")
        if not re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", self.builder_workflow, flags=re.ASCII):
            raise ValueError("BUILDER_WORKFLOW is a workflow file's path, .github/workflows/<name>.yml")
        if not all(
            re.fullmatch("[1-9][0-9]*", i) for i in (self.builder_repository_id, self.builder_repository_owner_id)
        ):
            raise ValueError("BUILDER_REPOSITORY_ID and BUILDER_REPOSITORY_OWNER_ID are GitHub's numeric ids")
        if not all(re.fullmatch(r"[0-9a-f]{40}", sha.strip()) for sha in self.builder_workflow_shas.split(",")):
            raise ValueError("BUILDER_WORKFLOW_SHAS are full commit SHAs, comma-separated")
        if self.builder_app_id.strip() == self.github_app_id.strip():
            # its `actions: write` would then reach every repository that App reads (docs/plan-builder-versions.md, B3)
            raise ValueError("BUILDER_APP_ID must be an App of its own, not GITHUB_APP_ID's")
        return self._role_repositories_are_whole()

    def _role_repositories_are_whole(self) -> Self:
        # Each repository is one role's alone, and no other's: a token is matched to its repository by id, and a
        # version's run to its role by repository, so one shared (or the public one) would build, or report for,
        # another role's entries.
        roles: set[str] = set()
        names = {self.builder_repository.lower()}
        ids = {self.builder_repository_id}
        for entry in self.builder_role_repositories:
            role = entry.role
            if role.strip() in ("", DEFAULT_ROLE) or role != role.strip():
                # every signed-in caller holds DEFAULT_ROLE, and a role is matched as spelled
                raise ValueError(
                    f"BUILDER_ROLE_REPOSITORIES' roles are access roles as spelled, never empty or {DEFAULT_ROLE!r}"
                )
            if not re.fullmatch(r"[\w.-]+/[\w.-]+", entry.repository, flags=re.ASCII):
                raise ValueError("BUILDER_ROLE_REPOSITORIES' repositories are owner/name")
            if not all(re.fullmatch("[1-9][0-9]*", i) for i in (entry.repository_id, entry.owner_id)):
                raise ValueError("BUILDER_ROLE_REPOSITORIES' repository_id and owner_id are GitHub's numeric ids")
            if role in roles:
                raise ValueError(f"BUILDER_ROLE_REPOSITORIES names role {role!r} twice")
            if entry.repository.lower() in names or entry.repository_id in ids:
                raise ValueError(
                    f"BUILDER_ROLE_REPOSITORIES' {entry.repository} is named twice, or is BUILDER_REPOSITORY: each"
                    " role's repository is its own"
                )
            roles.add(role)
            names.add(entry.repository.lower())
            ids.add(entry.repository_id)
        return self

    @field_validator("webapp_document_origins")
    @classmethod
    def _document_origins_are_exact(cls, value: list[str]) -> list[str]:
        # Fails the deployment at startup rather than widening the policy past the hosts that were named.
        for origin in value:
            match = DOCUMENT_ORIGIN.fullmatch(origin)
            if not match or int(match["port"] or 0) > 65535:
                raise ValueError(
                    f"WEBAPP_DOCUMENT_ORIGINS must hold exact https origins (lower-case https://host or"
                    f" https://host:port, no path, wildcard, user name or space); {origin!r} is not one"
                )
        return value

    @field_validator("admin_role", "environment_admin_role", "environment_builder_role", "suite_curator_role")
    @classmethod
    def _admin_role_is_not_everyone(cls, value: str, info: ValidationInfo) -> str:
        # Fails the deployment at startup (settings load at import) rather than granting every signed-in caller.
        if value.strip() == DEFAULT_ROLE:
            what = {
                "admin_role": "read every private simulation",
                "environment_admin_role": "create and change environment versions",
                "environment_builder_role": "build and run their own, unreviewed commits",
                "suite_curator_role": "mark and clear suites' known problems",
            }[str(info.field_name)]
            raise ValueError(
                f"{str(info.field_name).upper()} must not be {DEFAULT_ROLE!r}: every signed-in caller holds that role,"
                f" so it would let anyone who signs in {what}. Name a role only administrators hold, or leave it empty"
            )
        return value

    @model_validator(mode="after")
    def _role_builds_need_their_artifact_settings(self) -> Self:
        # Fails at startup rather than spending a role's build minutes on a run that could never be converted.
        if not self.builder_role_repositories:
            return self
        if self.build_backend != "k8s":
            raise ValueError(
                "BUILDER_ROLE_REPOSITORIES needs BUILD_BACKEND=k8s: a role's build is converted in the cluster"
            )
        if not (self.build_k8s_artifact_image and self.build_k8s_accounts_configmap):
            raise ValueError(
                "BUILDER_ROLE_REPOSITORIES needs BUILD_K8S_ARTIFACT_IMAGE and BUILD_K8S_ACCOUNTS_CONFIGMAP: a role's "
                "build is converted from its artifact, and cannot be without them"
            )
        return self

    @model_validator(mode="after")
    def _artifact_scratch_fits_the_pod(self) -> Self:
        # Fails at startup rather than promise a scratch volume the pod's own limit would evict first: the cap sizes the
        # volume, and a pod limited below it is killed at the lower figure, with a generic failure.
        if not self.builder_role_repositories or not self.build_k8s_ephemeral_storage:
            return self
        from kubernetes.utils.quantity import parse_quantity

        scratch = SCRATCH_CAP_FACTOR * self.builder_artifact_max_bytes
        if scratch > parse_quantity(self.build_k8s_ephemeral_storage):  # type: ignore[no-untyped-call]
            raise ValueError(
                f"BUILDER_ARTIFACT_MAX_BYTES ({self.builder_artifact_max_bytes}) times {SCRATCH_CAP_FACTOR}, the"
                f" conversion's scratch volume ({scratch} bytes), is more than BUILD_K8S_EPHEMERAL_STORAGE"
                f" ({self.build_k8s_ephemeral_storage}): the pod would be evicted at its own limit first. Lower the"
                " cap or raise the limit"
            )
        return self


@lru_cache
def _load_settings() -> Settings:
    """Load settings from the environment once. Never call directly; use get_settings()."""
    return Settings()


# Active override layers, innermost last. Each layer is owned by exactly one caller
# (normally a test fixture) and is removed by identity, so teardown order does not
# matter and two callers overriding disjoint fields compose. Whole-object replacement
# would not: it cannot tell a disjoint override from a conflicting one.
_settings_layers: list[dict[str, Any]] = []


def get_settings() -> Settings:
    """Return the effective settings.

    With no override active this is the cached environment-derived object. With layers
    active it is a fresh copy on every call, so a caller that captured a Settings earlier
    keeps the older view -- resolve settings at use, not at construction.
    """
    if not _settings_layers:
        return _load_settings()
    merged: dict[str, Any] = {}
    for layer in _settings_layers:
        merged.update(layer)
    return _load_settings().model_copy(update=merged)


@contextmanager
def override_settings(**fields: Any) -> Iterator[Settings]:
    """Temporarily override individual settings fields.

    Raises if a field is already overridden by another active layer, so contention
    surfaces at setup instead of resolving silently to whichever caller ran last.
    """
    unknown = fields.keys() - type(_load_settings()).model_fields.keys()
    if unknown:
        raise KeyError(f"unknown settings field(s): {sorted(unknown)}")
    clashes = {key for layer in _settings_layers for key in layer} & fields.keys()
    if clashes:
        raise RuntimeError(f"settings already overridden by an active layer: {sorted(clashes)}")
    layer = dict(fields)
    _settings_layers.append(layer)
    try:
        yield get_settings()
    finally:
        _settings_layers.remove(layer)


def get_local_cache_dir() -> Path:
    settings = get_settings()
    local_cache_dir = Path(settings.storage_local_cache_dir)
    local_cache_dir.mkdir(parents=True, exist_ok=True)
    return local_cache_dir
