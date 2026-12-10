from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define

T = TypeVar("T", bound="BranchCommit")


@_attrs_define
class BranchCommit:
    """A full commit on a branch of an entry's own repository: that branch's head or behind it, checked with GitHub
    (a fork's commit is refused, though GitHub serves it as the repository's own). In an administrator's version, only
    for an entry flagged `updates: branches`; in a builder's, for any public entry installed from git
    (docs/plan-builder-versions.md, B2).

        Attributes:
            branch (str): The branch's name in the entry's repository, as git names it (never owner:branch)
            commit (str): 40 lowercase hexadecimal characters
    """

    branch: str
    commit: str

    def to_dict(self) -> dict[str, Any]:
        branch = self.branch

        commit = self.commit

        field_dict: dict[str, Any] = {}

        field_dict.update({
            "branch": branch,
            "commit": commit,
        })

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        branch = d.pop("branch")

        commit = d.pop("commit")

        branch_commit = cls(
            branch=branch,
            commit=commit,
        )

        return branch_commit
