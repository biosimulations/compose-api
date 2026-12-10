"""Whether a commit is one a flagged registry entry may move to (docs/plan-entry-updates.md, E3): on its repository's
default branch (`updates: main`), one a release tag points at (`updates: tags`), or one on a named branch of the
repository itself (`updates: branches`). Asked of GitHub's API, anonymously unless GITHUB_TOKEN is set, as
`registry/catalog.py` does, or with a token the caller holds for a private repository (`github_client`); only an
environment administrator's request asks."""

import os
import re
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter

_COMMIT = re.compile(r"[0-9a-f]{40}")  # matched whole (`fullmatch`): `$` would take a trailing newline
# What git refuses anywhere in a branch's name (git-check-ref-format(1)): a control character or space, ~ ^ : ? * [ \,
# `..`, `@{`, `//`. `_branch_name` adds the rules for a name's start, end and parts. They are a second line, behind the
# lookup in the repository itself: `:` most, which GitHub's compare reads as another repository's branch
# (`owner:branch`); the name never reaches compare here, and the branch lookup answers 404 for it.
_NOT_IN_A_BRANCH = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//")
_REPOSITORY = re.compile(r"^https://github\.com/(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?$")
_API = "https://api.github.com"
# What requests to GitHub go through when set: the test seam, as `source_credentials.transport` is.
transport: httpx.AsyncBaseTransport | None = None

Updates = Literal["main", "tags", "branches"]


class CommitRefusedError(ValueError):
    """The commit is not one the entry may move to, or does not exist."""


class UpstreamUnavailableError(RuntimeError):
    """GitHub could not be asked."""


class _Repository(BaseModel):
    default_branch: str


class _Comparison(BaseModel):
    status: str  # how the commit stands to the base: identical, behind (an ancestor), ahead, diverged


class _Commit(BaseModel):
    sha: str


class _Branch(BaseModel):
    name: str
    commit: _Commit


class _Tag(BaseModel):
    name: str
    commit: _Commit


_TAGS = TypeAdapter(list[_Tag])


def repository_of(git_url: str) -> str:
    """``owner/name`` of a GitHub repository URL; only GitHub repositories can be followed."""
    match = _REPOSITORY.match(git_url)
    if match is None:
        raise CommitRefusedError(f"{git_url} is not a GitHub repository, so its commits cannot be checked")
    return f"{match['owner']}/{match['name']}"


def github_client(token: str | None = None) -> httpx.AsyncClient:
    """GitHub's API, as ``token`` (a private repository's, read-only) or GITHUB_TOKEN, or anonymously."""
    token = token or os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", **({"Authorization": f"Bearer {token}"} if token else {})}
    return httpx.AsyncClient(base_url=_API, headers=headers, timeout=20, follow_redirects=True, transport=transport)


async def _get(client: httpx.AsyncClient, path: str) -> httpx.Response | None:
    """The answer, or None for a 404 (or GitHub's 422 for a commit it cannot compare)."""
    try:
        response = await client.get(path)
    except httpx.HTTPError as e:
        raise UpstreamUnavailableError(f"GitHub could not be asked: {e}") from e
    if response.status_code in (404, 422):
        return None
    if response.status_code != 200:
        raise UpstreamUnavailableError(f"GitHub answered {response.status_code} for {path}")
    return response


async def allowed_commit(
    git_url: str, ref: str, updates: Updates, client: httpx.AsyncClient | None = None, branch: str | None = None
) -> str:
    """The full commit ``ref`` names, if the entry may move to it: a 40-character commit on the default branch, or
    the default branch's name for its head (`main`); a release tag or its commit (`tags`); a 40-character commit on
    ``branch`` of the repository itself, its head or behind it (`branches`, the only flag that is given a branch)."""
    async with client or github_client() as http:  # closed whatever is refused
        repository = check_request(git_url, ref, updates, branch)
        if updates == "tags":
            return await _tagged(http, repository, ref)
        if branch is not None:
            return await _on_branch(http, repository, branch, ref)
        return await _on_default_branch(http, repository, ref)


def check_request(git_url: str, ref: str, updates: Updates, branch: str | None) -> str:
    """The repository's ``owner/name``, if nothing about the request is refused before GitHub is asked: a GitHub
    repository; a branch for `branches` and for no other flag; for `branches`, a full commit and a name git allows a
    branch. What GitHub answers is :func:`allowed_commit`'s to check."""
    repository = repository_of(git_url)
    if updates == "branches" and branch is None:
        raise CommitRefusedError('name the branch the commit is on: give {"branch": ..., "commit": ...}')
    if updates != "branches" and branch is not None:
        raise CommitRefusedError(
            f"only an entry flagged `updates: branches` is given a branch; this one is `{updates}`"
        )
    if branch is not None:
        if not _COMMIT.fullmatch(ref):
            raise CommitRefusedError(
                f"{ref!r} is not a full commit: give 40 lowercase hexadecimal characters (the branch's name goes in"
                " `branch`)"
            )
        _branch_name(branch)
    return repository


def _branch_name(name: str) -> str:
    """``name``, if git allows a branch to be named so (git-check-ref-format(1))."""
    parts = name.split("/")
    if (
        name in ("", "@", "HEAD")  # `@` alone, and a branch git will not make (`git branch HEAD`)
        or _NOT_IN_A_BRANCH.search(name)
        or name.startswith(("/", "-"))
        or name.endswith(("/", "."))
        or any(part.startswith(".") or part.endswith(".lock") for part in parts)
    ):
        raise CommitRefusedError(f"{name!r} is not a name git allows a branch")
    return name


async def _on_branch(http: httpx.AsyncClient, repository: str, branch: str, ref: str) -> str:
    """A full commit on ``branch`` of the repository itself: the branch's head, or behind it. The commit alone proves
    nothing: GitHub serves a commit pushed to any fork as the repository's own (`/repos/{repository}/commits/{sha}`
    answers 200 for it). So the branch is looked up in this repository, by its name (never `owner:branch`), and the
    commit compared with the head it has now: identical or behind it (an ancestor), never ahead of it or off it. The
    name GitHub answers with must be the one given (a renamed branch answers with its new name), so that the branch
    recorded is the branch checked. ``ref`` and ``branch`` have passed :func:`check_request`."""
    found = await _get(http, f"/repos/{repository}/branches/{quote(branch, safe='')}")
    if found is None:
        raise CommitRefusedError(f"{repository} has no branch {branch!r}")
    answered = _Branch.model_validate_json(found.content)
    if answered.name != branch:
        raise CommitRefusedError(
            f"{repository} answers for {branch!r} with its branch {answered.name!r}: give that name"
        )
    head = answered.commit.sha
    if not _COMMIT.fullmatch(head):
        raise UpstreamUnavailableError(f"GitHub gave no commit for {repository}@{branch}")
    compared = await _get(http, f"/repos/{repository}/compare/{head}...{ref}")
    if compared is None:
        raise CommitRefusedError(f"{repository} has no commit {ref}")
    status = _Comparison.model_validate_json(compared.content).status
    if status not in ("identical", "behind"):
        raise CommitRefusedError(f"{ref} is not on {repository}'s branch {branch!r} ({status})")
    return ref


async def _on_default_branch(http: httpx.AsyncClient, repository: str, ref: str) -> str:
    found = await _get(http, f"/repos/{repository}")
    if found is None:
        raise CommitRefusedError(f"no repository {repository} on GitHub")
    branch = _Repository.model_validate_json(found.content).default_branch
    if not _COMMIT.fullmatch(ref):
        if ref not in (branch, "HEAD"):
            raise CommitRefusedError(
                f"{ref!r}: give a full 40-character commit, or {branch!r} for the head of {repository}'s default branch"
            )
        head = await _get(http, f"/repos/{repository}/commits/{branch}")
        if head is None:
            raise CommitRefusedError(f"{repository} has no branch {branch!r}")
        sha = _Commit.model_validate_json(head.content).sha
        if not _COMMIT.fullmatch(sha):
            raise UpstreamUnavailableError(f"GitHub gave no commit for {repository}@{branch}")
        return sha
    compared = await _get(http, f"/repos/{repository}/compare/{branch}...{ref}")
    if compared is None:
        raise CommitRefusedError(f"{repository} has no commit {ref}")
    status = _Comparison.model_validate_json(compared.content).status
    if status not in ("identical", "behind"):
        raise CommitRefusedError(f"{ref} is not on {repository}'s default branch {branch!r} ({status})")
    return ref


async def _tagged(http: httpx.AsyncClient, repository: str, ref: str) -> str:
    found = await _get(http, f"/repos/{repository}/tags?per_page=100")
    if found is None:
        raise CommitRefusedError(f"no repository {repository} on GitHub")
    tags = _TAGS.validate_json(found.content)
    for tag in tags:
        if ref in (tag.name, tag.commit.sha):
            return tag.commit.sha
    raise CommitRefusedError(f"{ref!r} is neither a release tag of {repository} nor the commit of one")
