from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

T = TypeVar("T", bound="NewEnvironmentVersionEntries")


@_attrs_define
class NewEnvironmentVersionEntries:
    """A composed environment's flagged entries (`updates` in the manifest) moved to another commit, by entry id: a full
    commit on the repository's default branch, or the branch's name for its head (`updates: main`); a release tag or its
    commit (`updates: tags`); a full commit of any branch (`updates: branches`, which makes a version only its maker and
    the other environment administrators run, until an administrator makes it the default). Checked with GitHub;
    docs/plan-entry-updates.md

    """

    additional_properties: dict[str, str] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        new_environment_version_entries = cls()

        new_environment_version_entries.additional_properties = d
        return new_environment_version_entries

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> str:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: str) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
