from http import HTTPStatus
from typing import Any

import httpx

from ... import errors
from ...client import AuthenticatedClient, Client
from ...models.error_detail import ErrorDetail
from ...models.mash_up_version_check import MashUpVersionCheck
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
        "url": "/registry/mash-ups/versions/check",
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ErrorDetail | MashUpVersionCheck | UnprocessableError | None:
    if response.status_code == 200:
        response_200 = MashUpVersionCheck.from_dict(response.json())

        return response_200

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

    if response.status_code == 503:
        response_503 = ErrorDetail.from_dict(response.json())

        return response_503

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[ErrorDetail | MashUpVersionCheck | UnprocessableError]:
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
) -> Response[ErrorDetail | MashUpVersionCheck | UnprocessableError]:
    """Whether POST /registry/mash-ups/versions would make this version, asked before its commits are
    pushed

     The same request as `POST /registry/mash-ups/versions`, checked as it is, by the same rules, with
    the same
    answers (401, 403, 422, 429, in the same words), but nothing is made and GitHub is not asked: so a
    client may ask
    before it pushes the commits it names. Only GitHub's answer is left to the request itself: that each
    commit is
    on its branch of the entry's own repository (a commit that is not yet pushed is not).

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
        Response[ErrorDetail | MashUpVersionCheck | UnprocessableError]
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
) -> ErrorDetail | MashUpVersionCheck | UnprocessableError | None:
    """Whether POST /registry/mash-ups/versions would make this version, asked before its commits are
    pushed

     The same request as `POST /registry/mash-ups/versions`, checked as it is, by the same rules, with
    the same
    answers (401, 403, 422, 429, in the same words), but nothing is made and GitHub is not asked: so a
    client may ask
    before it pushes the commits it names. Only GitHub's answer is left to the request itself: that each
    commit is
    on its branch of the entry's own repository (a commit that is not yet pushed is not).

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
        ErrorDetail | MashUpVersionCheck | UnprocessableError
    """

    return sync_detailed(
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    body: NewMashUpVersion,
) -> Response[ErrorDetail | MashUpVersionCheck | UnprocessableError]:
    """Whether POST /registry/mash-ups/versions would make this version, asked before its commits are
    pushed

     The same request as `POST /registry/mash-ups/versions`, checked as it is, by the same rules, with
    the same
    answers (401, 403, 422, 429, in the same words), but nothing is made and GitHub is not asked: so a
    client may ask
    before it pushes the commits it names. Only GitHub's answer is left to the request itself: that each
    commit is
    on its branch of the entry's own repository (a commit that is not yet pushed is not).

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
        Response[ErrorDetail | MashUpVersionCheck | UnprocessableError]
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
) -> ErrorDetail | MashUpVersionCheck | UnprocessableError | None:
    """Whether POST /registry/mash-ups/versions would make this version, asked before its commits are
    pushed

     The same request as `POST /registry/mash-ups/versions`, checked as it is, by the same rules, with
    the same
    answers (401, 403, 422, 429, in the same words), but nothing is made and GitHub is not asked: so a
    client may ask
    before it pushes the commits it names. Only GitHub's answer is left to the request itself: that each
    commit is
    on its branch of the entry's own repository (a commit that is not yet pushed is not).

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
        ErrorDetail | MashUpVersionCheck | UnprocessableError
    """

    return (
        await asyncio_detailed(
            client=client,
            body=body,
        )
    ).parsed
