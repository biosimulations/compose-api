from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar

from attrs import define as _attrs_define
from attrs import field as _attrs_field

from ..models.mash_up_version_check_built_on import MashUpVersionCheckBuiltOn

T = TypeVar("T", bound="MashUpVersionCheck")


@_attrs_define
class MashUpVersionCheck:
    """What `POST /registry/mash-ups/versions` would do with the same request, as far as it can be told before its
    commits are pushed: it would be accepted, as a version of this mash-up, built here, on GitHub's runners, or in
    this cluster's sandbox.

        Attributes:
            environment (str): The mash-up the version would be of (made with it, if new)
            built_on (MashUpVersionCheckBuiltOn): here: an administrator's version, built in this cluster; github: a builder
                version, built on GitHub's runners; sandbox: a builder version with a private entry, built in this cluster's
                sandbox, where the builder's code runs unprivileged, with no credential and no way into the cluster's network
                (docs/plan-builder-versions.md)
    """

    environment: str
    built_on: MashUpVersionCheckBuiltOn
    additional_properties: dict[str, Any] = _attrs_field(init=False, factory=dict)

    def to_dict(self) -> dict[str, Any]:
        environment = self.environment

        built_on = self.built_on.value

        field_dict: dict[str, Any] = {}
        field_dict.update(self.additional_properties)
        field_dict.update({
            "environment": environment,
            "built_on": built_on,
        })

        return field_dict

    @classmethod
    def from_dict(cls: type[T], src_dict: Mapping[str, Any]) -> T:
        d = dict(src_dict)
        environment = d.pop("environment")

        built_on = MashUpVersionCheckBuiltOn(d.pop("built_on"))

        mash_up_version_check = cls(
            environment=environment,
            built_on=built_on,
        )

        mash_up_version_check.additional_properties = d
        return mash_up_version_check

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
