from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, cast

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..models.curation_level import CurationLevel
from ..types import UNSET, Unset

T = TypeVar("T", bound="EntryRef")


@_attrs_define
class EntryRef:
    """The registry entry a component belongs to (by module root), its curation level, and the commit its git install
    is at in the environment: the environment's pin, else the entry's own (None when it installs otherwise).

        Attributes:
            id (str):
            level (CurationLevel): The curation ladder, lowest first. Order matters: comparisons use the declaration order.
            commit (None | str | Unset):
    """

    id: str
    level: CurationLevel
    commit: None | str | Unset = UNSET
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        id = self.id

        level = self.level.value

        commit: None | str | Unset
        if isinstance(self.commit, Unset):
            commit = UNSET
        else:
            commit = self.commit

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update({
            "id": id,
            "level": level,
        })
        if commit is not UNSET:
            field_dict["commit"] = commit

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        id = d.pop("id")

        level = CurationLevel(d.pop("level"))

        def _parse_commit(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        commit = _parse_commit(d.pop("commit", UNSET))

        entry_ref = cls(
            id=id,
            level=level,
            commit=commit,
        )

        entry_ref.additional_properties = d
        return entry_ref

    @property
    def additional_keys(self) -> list[str]:
        return list(self.additional_properties.keys())

    def __getitem__(self, key: str) -> Any:
        return self.additional_properties[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self.additional_properties[key] = value

    def __delitem__(self, key: str) -> None:
        del self.additional_properties[key]

    def __contains__(self, key: str) -> bool:
        return key in self.additional_properties
