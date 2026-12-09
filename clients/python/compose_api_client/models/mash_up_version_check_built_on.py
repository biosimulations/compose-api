from enum import StrEnum


class MashUpVersionCheckBuiltOn(StrEnum):
    GITHUB = "github"
    HERE = "here"

    def __str__(self) -> str:
        return str(self.value)
