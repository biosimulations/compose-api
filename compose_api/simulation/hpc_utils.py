import hashlib
from pathlib import Path

from compose_api.common.gateway.models import Namespace
from compose_api.config import get_settings
from compose_api.simulation.containerization import ContainerizationFileRepr
from compose_api.simulation.models import (
    JobType,
    SimulatorVersion,
)


def _namespace_path() -> Path:
    settings = get_settings()
    return Path(settings.simulation_store_base_path) / settings.namespace


def get_slurm_log_file(slurm_job_name: str) -> Path:
    return _namespace_path() / "htclogs" / f"{slurm_job_name}.out"


def get_slurm_sim_log_file(experiment_id: str) -> Path:
    """A simulation job's SLURM log, kept in its experiment directory so it can be served as a dataset (kind ``log``).
    Container builds still log to ``htclogs/``."""
    return get_slurm_sim_experiment_dir(experiment_id) / "job.out"


def get_slurm_submit_file(slurm_job_name: str) -> Path:
    return _namespace_path() / "slurm_sbatch" / f"{slurm_job_name}.sbatch"


def get_slurm_singularity_def_file(singularity_hash: str) -> Path:
    return _namespace_path() / "images" / f"{singularity_hash}.def"


def get_slurm_singularity_container_file(singularity_hash: str) -> Path:
    return _namespace_path() / "images" / f"{singularity_hash}.sif"


def get_image_inspection_file(singularity_hash: str, kind: str) -> Path:
    """What a build read from the image it made, beside it: ``installed.txt`` or ``interfaces.json``
    (docs/plan-environment-versions.md, V7)."""
    return _namespace_path() / "images" / f"{singularity_hash}.{kind}"


def get_slurm_sim_input_file_path(experiment_id: str, suffix: str = "omex") -> Path:
    """The submitted file on the cluster, named with its own suffix: the job script runs
    ``/experiment/<id>.<suffix>`` (job_script.py), so a ``.pbg`` stored as ``.omex`` is never found."""
    return get_slurm_sim_experiment_dir(experiment_id) / f"{experiment_id}.{suffix}"


def get_slurm_sim_output_directory_path(experiment_id: str) -> Path:
    return get_slurm_sim_experiment_dir(experiment_id) / "output"


def get_slurm_sim_results_file_path(experiment_id: str) -> Path:
    return get_slurm_sim_experiment_dir(experiment_id) / "results.zip"


def get_slurm_sim_experiment_dir(experiment_id: str) -> Path:
    return _namespace_path() / "sims" / f"experiment-{experiment_id}"


def get_slurm_staging_dir(experiment_id: str) -> Path:
    """Where the API stages a queued run's files on the store (docs/plan-durable-submission.md, Q1). Not the experiment
    directory, which stays the SLURM service user's: the worker copies the staged files there at dispatch."""
    return _namespace_path() / "staging" / experiment_id


def get_builder_artifact_staging_root() -> Path:
    """The folder under which the API stages each private build's downloaded artifact for its conversion Job
    (environments/artifact_conversion.py): one folder per Job, named for it."""
    return _namespace_path() / "builder-artifacts"


def get_builder_artifact_staging_dir(job_name: str) -> Path:
    """Where the API stages the zip the conversion Job ``job_name`` opens: written by the API, mounted read-only (and
    only this folder) by that Job's extract step."""
    return get_builder_artifact_staging_root() / job_name


def get_internal_experiment_dir(experiment_id: str, namespace: Namespace) -> Path:
    settings = get_settings()
    return Path(settings.internal_mount_dir) / f"{namespace.value}/sims/experiment-{experiment_id}"


def get_slurm_job_name(experiment_id: str) -> str:
    """
    Create a human-readable job name .
    """
    return f"{experiment_id}"


def get_correlation_id(random_string: str, job_type: JobType) -> str:
    """
    Generate a correlation ID for the Simulation based on its database ID and random string.
    """
    return f"{job_type.value}-{random_string}"


def format_experiment_path(experiment_dirname: str, namespace: Namespace = Namespace.TEST) -> Path:
    base_path = f"/projects/CRBM/compose_api/{namespace}/sims"
    return Path(base_path) / experiment_dirname


def get_experiment_id(simulator: SimulatorVersion, random_str: str) -> str:
    return f"{simulator.container_def_hash}_{random_str}"


def get_singularity_hash(singularity_def_rep: ContainerizationFileRepr) -> str:
    return hashlib.md5(singularity_def_rep.representation.encode("utf-8")).hexdigest()  # noqa: S324
