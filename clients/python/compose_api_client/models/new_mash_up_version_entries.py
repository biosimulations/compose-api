from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field

if TYPE_CHECKING:
    from ..models.branch_commit import BranchCommit


T = TypeVar("T", bound="NewMashUpVersionEntries")


@_attrs_define
class NewMashUpVersionEntries:
    """Entries to move, by id, as their `updates` flag in the manifest allows (as on POST
    .../environments/{name}/versions): {branch, commit} for `branches`; a builder gives {branch, commit} for any entry.
    The version is runnable by its maker and the environment administrators: an administrator's until one makes it the
    default, a builder's always. docs/plan-entry-updates.md, docs/plan-builder-versions.md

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
        new_mash_up_version_entries = cls()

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

        new_mash_up_version_entries.additional_properties = additional_properties
        return new_mash_up_version_entries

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
