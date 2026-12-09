from http import HTTPStatus
from typing import Any

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.environment_version import EnvironmentVersion
from ...models.error_detail import ErrorDetail
from ...models.new_mash_up_version import NewMashUpVersion
from ...models.unprocessable_error import UnprocessableError
from ...types import Response


def _get_kwargs(
    *,
    body: NewMashUpVersion,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/registry/mash-ups/versions",
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> EnvironmentVersion | ErrorDetail | UnprocessableError | None:
    if response.status_code == 201:
        response_201 = EnvironmentVersion.from_dict(response.json())

        return response_201

    if response.status_code == 401:
        response_401 = ErrorDetail.from_dict(response.json())

        return response_401

    if response.status_code == 403:
        response_403 = ErrorDetail.from_dict(response.json())

        return response_403

    if response.status_code == 422:
        response_422 = UnprocessableError.from_dict(response.json())

        return response_422

    if response.status_code == 429:
        response_429 = ErrorDetail.from_dict(response.json())

        return response_429

    if response.status_code == 502:
        response_502 = ErrorDetail.from_dict(response.json())

        return response_502

    if response.status_code == 503:
        response_503 = ErrorDetail.from_dict(response.json())

        return response_503

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[EnvironmentVersion | ErrorDetail | UnprocessableError]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
    body: NewMashUpVersion,
) -> Response[EnvironmentVersion | ErrorDetail | UnprocessableError]:
    """Make a version of the mash-up of exactly these entries, some at a commit of a branch

     The mash-up of exactly `entries` and `with` (named by its set, made if it does not exist), with each
    of
    `entries` at its commit. This version is **runnable by you and the other environment
    administrators** until an
    administrator makes it the default (`PUT …/default`), whatever the flag of its entries: no run is
    given it before.
    A commit on a branch of an entry's repository needs `updates: branches` in the manifest and is given
    as `{branch,
    commit}`: a full commit (the name `main` is not taken for it), that branch's head or behind it,
    checked with GitHub
    in the entry's own repository, so a fork's commit is refused. It is `resolving`, then `building`,
    then `ready`; it
    never becomes the default by this call.

    **An administrator's is built here**, from code no one has reviewed, as root in the privileged build
    pod. A
    workspace that installs from the mash-up's entries is built without rebuilding the shared
    environment
    (docs/plan-entry-updates.md, "A commit on any branch").

    **A builder's** (`environment_builder_role`, on a service with a builder repository) is a **builder
    version**,
    built from the builder's own commits on GitHub's runners, never in this cluster's build pod
    (docs/plan-builder-versions.md): every entry it moves is `{branch, commit}`, on a branch of the
    entry's own
    repository, whatever the entry's flag; at least one moves. One with a private entry (whose access
    role the builder
    holds) is built in this cluster's **sandbox** instead, where the builder's code runs unprivileged,
    with no
    credential and no way into the cluster's network, on a service that offers it
    (`PRIVATE_BUILDER_ROUTE`), and is
    refused on any other. It is runnable, and visible, by its creator alone (and administrators),
    is never made the default, and counts in its creator's versions being built (429 over the limit). It
    is
    `resolving` while its run builds it, then `building` while its image is pulled, then `ready`.

    Args:
        body (NewMashUpVersion): A version of the mash-up of exactly these registry entries (an
            environment administrator's, or a builder's
            builder version): some moved to another commit (on a branch of their repository, for an
            entry flagged `branches`,
            or for any entry of a builder's), the rest at the manifest's own.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EnvironmentVersion | ErrorDetail | UnprocessableError]
    """

    kwargs = _get_kwargs(
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
    body: NewMashUpVersion,
) -> EnvironmentVersion | ErrorDetail | UnprocessableError | None:
    """Make a version of the mash-up of exactly these entries, some at a commit of a branch

     The mash-up of exactly `entries` and `with` (named by its set, made if it does not exist), with each
    of
    `entries` at its commit. This version is **runnable by you and the other environment
    administrators** until an
    administrator makes it the default (`PUT …/default`), whatever the flag of its entries: no run is
    given it before.
    A commit on a branch of an entry's repository needs `updates: branches` in the manifest and is given
    as `{branch,
    commit}`: a full commit (the name `main` is not taken for it), that branch's head or behind it,
    checked with GitHub
    in the entry's own repository, so a fork's commit is refused. It is `resolving`, then `building`,
    then `ready`; it
    never becomes the default by this call.

    **An administrator's is built here**, from code no one has reviewed, as root in the privileged build
    pod. A
    workspace that installs from the mash-up's entries is built without rebuilding the shared
    environment
    (docs/plan-entry-updates.md, "A commit on any branch").

    **A builder's** (`environment_builder_role`, on a service with a builder repository) is a **builder
    version**,
    built from the builder's own commits on GitHub's runners, never in this cluster's build pod
    (docs/plan-builder-versions.md): every entry it moves is `{branch, commit}`, on a branch of the
    entry's own
    repository, whatever the entry's flag; at least one moves. One with a private entry (whose access
    role the builder
    holds) is built in this cluster's **sandbox** instead, where the builder's code runs unprivileged,
    with no
    credential and no way into the cluster's network, on a service that offers it
    (`PRIVATE_BUILDER_ROUTE`), and is
    refused on any other. It is runnable, and visible, by its creator alone (and administrators),
    is never made the default, and counts in its creator's versions being built (429 over the limit). It
    is
    `resolving` while its run builds it, then `building` while its image is pulled, then `ready`.

    Args:
        body (NewMashUpVersion): A version of the mash-up of exactly these registry entries (an
            environment administrator's, or a builder's
            builder version): some moved to another commit (on a branch of their repository, for an
            entry flagged `branches`,
            or for any entry of a builder's), the rest at the manifest's own.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EnvironmentVersion | ErrorDetail | UnprocessableError
    """

    return sync_detailed(
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    body: NewMashUpVersion,
) -> Response[EnvironmentVersion | ErrorDetail | UnprocessableError]:
    """Make a version of the mash-up of exactly these entries, some at a commit of a branch

     The mash-up of exactly `entries` and `with` (named by its set, made if it does not exist), with each
    of
    `entries` at its commit. This version is **runnable by you and the other environment
    administrators** until an
    administrator makes it the default (`PUT …/default`), whatever the flag of its entries: no run is
    given it before.
    A commit on a branch of an entry's repository needs `updates: branches` in the manifest and is given
    as `{branch,
    commit}`: a full commit (the name `main` is not taken for it), that branch's head or behind it,
    checked with GitHub
    in the entry's own repository, so a fork's commit is refused. It is `resolving`, then `building`,
    then `ready`; it
    never becomes the default by this call.

    **An administrator's is built here**, from code no one has reviewed, as root in the privileged build
    pod. A
    workspace that installs from the mash-up's entries is built without rebuilding the shared
    environment
    (docs/plan-entry-updates.md, "A commit on any branch").

    **A builder's** (`environment_builder_role`, on a service with a builder repository) is a **builder
    version**,
    built from the builder's own commits on GitHub's runners, never in this cluster's build pod
    (docs/plan-builder-versions.md): every entry it moves is `{branch, commit}`, on a branch of the
    entry's own
    repository, whatever the entry's flag; at least one moves. One with a private entry (whose access
    role the builder
    holds) is built in this cluster's **sandbox** instead, where the builder's code runs unprivileged,
    with no
    credential and no way into the cluster's network, on a service that offers it
    (`PRIVATE_BUILDER_ROUTE`), and is
    refused on any other. It is runnable, and visible, by its creator alone (and administrators),
    is never made the default, and counts in its creator's versions being built (429 over the limit). It
    is
    `resolving` while its run builds it, then `building` while its image is pulled, then `ready`.

    Args:
        body (NewMashUpVersion): A version of the mash-up of exactly these registry entries (an
            environment administrator's, or a builder's
            builder version): some moved to another commit (on a branch of their repository, for an
            entry flagged `branches`,
            or for any entry of a builder's), the rest at the manifest's own.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EnvironmentVersion | ErrorDetail | UnprocessableError]
    """

    kwargs = _get_kwargs(
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
    body: NewMashUpVersion,
) -> EnvironmentVersion | ErrorDetail | UnprocessableError | None:
    """Make a version of the mash-up of exactly these entries, some at a commit of a branch

     The mash-up of exactly `entries` and `with` (named by its set, made if it does not exist), with each
    of
    `entries` at its commit. This version is **runnable by you and the other environment
    administrators** until an
    administrator makes it the default (`PUT …/default`), whatever the flag of its entries: no run is
    given it before.
    A commit on a branch of an entry's repository needs `updates: branches` in the manifest and is given
    as `{branch,
    commit}`: a full commit (the name `main` is not taken for it), that branch's head or behind it,
    checked with GitHub
    in the entry's own repository, so a fork's commit is refused. It is `resolving`, then `building`,
    then `ready`; it
    never becomes the default by this call.

    **An administrator's is built here**, from code no one has reviewed, as root in the privileged build
    pod. A
    workspace that installs from the mash-up's entries is built without rebuilding the shared
    environment
    (docs/plan-entry-updates.md, "A commit on any branch").

    **A builder's** (`environment_builder_role`, on a service with a builder repository) is a **builder
    version**,
    built from the builder's own commits on GitHub's runners, never in this cluster's build pod
    (docs/plan-builder-versions.md): every entry it moves is `{branch, commit}`, on a branch of the
    entry's own
    repository, whatever the entry's flag; at least one moves. One with a private entry (whose access
    role the builder
    holds) is built in this cluster's **sandbox** instead, where the builder's code runs unprivileged,
    with no
    credential and no way into the cluster's network, on a service that offers it
    (`PRIVATE_BUILDER_ROUTE`), and is
    refused on any other. It is runnable, and visible, by its creator alone (and administrators),
    is never made the default, and counts in its creator's versions being built (429 over the limit). It
    is
    `resolving` while its run builds it, then `building` while its image is pulled, then `ready`.

    Args:
        body (NewMashUpVersion): A version of the mash-up of exactly these registry entries (an
            environment administrator's, or a builder's
            builder version): some moved to another commit (on a branch of their repository, for an
            entry flagged `branches`,
            or for any entry of a builder's), the rest at the manifest's own.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EnvironmentVersion | ErrorDetail | UnprocessableError
    """

    return (
        await asyncio_detailed(
            client=client,
            body=body,
        )
    ).parsed
