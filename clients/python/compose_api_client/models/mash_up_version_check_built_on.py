from enum import StrEnum


class MashUpVersionCheckBuiltOn(StrEnum):
    GITHUB = "github"
    HERE = "here"
    SANDBOX = "sandbox"

    def __str__(self) -> str:
        return str(self.value)
