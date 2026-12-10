from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field

if TYPE_CHECKING:
    from ..models.branch_commit import BranchCommit


T = TypeVar("T", bound="NewEnvironmentVersionEntries")


@_attrs_define
class NewEnvironmentVersionEntries:
    """A composed environment's flagged entries (`updates` in the manifest) moved to another commit, by entry id: a full
    commit on the repository's default branch, or the branch's name for its head (`updates: main`); a release tag or its
    commit (`updates: tags`); {branch, commit}, a full commit on a branch of the repository (`updates: branches`, which
    makes a version only its maker and the other environment administrators run, until an administrator makes it the
    default). Checked with GitHub; docs/plan-entry-updates.md

    """

    additional_properties: dict[str, BranchCommit | str] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        from ..models.branch_commit import BranchCommit  # noqa: PLC0415

        field_dict: dict[str, Any] = {}
        for prop_name, prop in self.additional_properties.items():
            if isinstance(prop, BranchCommit):
                field_dict[prop_name] = prop.to_dict()
            else:
                field_dict[prop_name] = prop

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.branch_commit import BranchCommit  # noqa: PLC0415

        d = dict(src_dict)
        new_environment_version_entries = cls()

        additional_properties = {}
        for prop_name, prop_dict in d.items():

            def _parse_additional_property(data: object) -> BranchCommit | str:
                try:
                    if not isinstance(data, dict):
                        raise TypeError()
                    additional_property_type_1 = BranchCommit.from_dict(data)

                    return additional_property_type_1
                except (TypeError, ValueError, AttributeError, KeyError):
                    pass
                return cast(BranchCommit | str, data)

            additional_property = _parse_additional_property(prop_dict)

            additional_properties[prop_name] = additional_property

        new_environment_version_entries.additional_properties = additional_properties
        return new_environment_version_entries

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> BranchCommit | str:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: BranchCommit | str) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
