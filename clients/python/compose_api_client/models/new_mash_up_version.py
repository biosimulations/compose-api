from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypeVar, cast

from attrs import define as _attrs_define

from ..types import UNSET, Unset

if TYPE_CHECKING:
    from ..models.new_mash_up_version_entries import NewMashUpVersionEntries


T = TypeVar("T", bound="NewMashUpVersion")


@_attrs_define
class NewMashUpVersion:
    """A version of the mash-up of exactly these registry entries (an environment administrator's, or a builder's
    builder version): some moved to another commit (on a branch of their repository, for an entry flagged `branches`,
    or for any entry of a builder's), the rest at the manifest's own.

        Attributes:
            entries (NewMashUpVersionEntries): Entries to move, by id, as their `updates` flag in the manifest allows (as on
                POST .../environments/{name}/versions): {branch, commit} for `branches`; a builder gives {branch, commit} for
                any entry. The version is runnable by its maker and the environment administrators: an administrator's until one
                makes it the default, a builder's always. docs/plan-entry-updates.md, docs/plan-builder-versions.md
            with_ (list[str] | Unset): More entries of the mash-up, at the manifest's commits
            note (None | str | Unset):
    """

    entries: NewMashUpVersionEntries
    with_: list[str] | Unset = UNSET
    note: None | str | Unset = UNSET

    def to_dict(self) -> dict[str, Any]:
        entries = self.entries.to_dict()

        with_: list[str] | Unset = UNSET
        if not isinstance(self.with_, Unset):
            with_ = self.with_

        note: None | str | Unset
        if isinstance(self.note, Unset):
            note = UNSET
        else:
            note = self.note

        field_dict: dict[str, Any] = {}

        field_dict.update({
            "entries": entries,
        })
        if with_ is not UNSET:
            field_dict["with"] = with_
        if note is not UNSET:
            field_dict["note"] = note

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        from ..models.new_mash_up_version_entries import NewMashUpVersionEntries  # noqa: PLC0415

        d = dict(src_dict)
        entries = NewMashUpVersionEntries.from_dict(d.pop("entries"))

        with_ = cast(list[str], d.pop("with", UNSET))

        def _parse_note(data: object) -> None | str | Unset:
            if data is None:
                return data
            if isinstance(data, Unset):
                return data
            return cast(None | str | Unset, data)

        note = _parse_note(d.pop("note", UNSET))

        new_mash_up_version = cls(
            entries=entries,
            with_=with_,
            note=note,
        )

        return new_mash_up_version
