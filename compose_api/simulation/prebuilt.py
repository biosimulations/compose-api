"""Prebuilt simulator images: run a submission in an image its owner publishes, instead of the shared one.

Every submission otherwise runs in one container whose package list is fixed here (the simulator
registry). A workspace with conda-forge dependencies or a compiled extension cannot be expressed that
way, so its owners publish an OCI image, and an administrator registers it, by digest, as a version of its
environment (`compose-api environments create <name> --image …`; docs/plan-environment-composition.md, D8.3). A
run in that environment gets an Apptainer definition that is just the image:

    Bootstrap: docker
    From: <image>

From there everything is unchanged:
- the definition's hash is the simulator version;
- the image is fetched once into ``images/<hash>.sif``, by pulling the image itself
  (:func:`prebuilt_image_of` gives ``_download_or_build_container`` the source);
- every job runs ``singularity run --compat --net --network none <sif> run /experiment/<id>.<suffix> -o <out> -n <t>``.

The image's ENTRYPOINT must answer that command.

Only images an administrator registered run, so a request can never pull an arbitrary image. Versions are pinned
by digest: the definition text, and so the cached SIF, is keyed on the reference.
"""

from compose_api.simulation.containerization import ContainerizationEngine, ContainerizationFileRepr

_HEADER = "Bootstrap: docker\nFrom: "
_ARCHIVE_HEADER = "Bootstrap: docker-archive\nFrom: "


def prebuilt_definition(image: str) -> ContainerizationFileRepr:
    """The Apptainer definition that is just ``image``."""
    return ContainerizationFileRepr(
        representation=f"{_HEADER}{image}\n", containerization_engine=ContainerizationEngine.APPTAINER
    )


def artifact_definition(image_sha256: str) -> ContainerizationFileRepr:
    """The definition of a private build's image: the docker-archive it was built as, named by its sha256 alone.

    Its SIF is made from that archive (the artifact's ``image.tar``) by the conversion Job, at the standard
    ``images/<hash>.sif``; no pull ever uses this text, and :func:`prebuilt_image_of` returns None for it, so nothing
    that pulls an image by name reaches it. Its hash is the simulator's identity: deterministic in the sha256 alone.
    """
    return ContainerizationFileRepr(
        representation=f"{_ARCHIVE_HEADER}image-sha256-{image_sha256}.tar\n",
        containerization_engine=ContainerizationEngine.APPTAINER,
    )


def is_archive_definition(definition: ContainerizationFileRepr) -> bool:
    """Whether ``definition`` is a private build's docker-archive (:func:`artifact_definition`): never pulled and never
    built from its text, only converted from its artifact (`builder_artifact_of`)."""
    return definition.representation.startswith(_ARCHIVE_HEADER)


def prebuilt_image_of(definition: ContainerizationFileRepr) -> str | None:
    """The image a :func:`prebuilt_definition` names, or None for any other definition."""
    text = definition.representation
    if not text.startswith(_HEADER):
        return None
    image = text[len(_HEADER) :].strip()
    return image if image and "\n" not in image else None
