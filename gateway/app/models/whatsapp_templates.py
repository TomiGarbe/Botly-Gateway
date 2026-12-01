"""Core -> Gateway WhatsApp (Meta) template management: whatsapp-templates-v1.

See docs/contracts/whatsapp-templates-v1/README.md.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

TEMPLATES_CONTRACT_VERSION = "whatsapp-templates-v1"
TEMPLATE_NAME_PATTERN = r"^[a-z0-9_]{1,512}$"
TEMPLATE_LANGUAGE_PATTERN = r"^[a-z]{2,3}(_[A-Z]{2})?$"
_PLACEHOLDER = re.compile(r"\{\{([^{}]*)\}\}")


def placeholder_count(text: str) -> int:
    """Return n for a text using exactly {{1}}..{{n}}; raise ValueError for anything else."""
    found = _PLACEHOLDER.findall(text)
    if "{{" in _PLACEHOLDER.sub("", text) or "}}" in _PLACEHOLDER.sub("", text):
        raise ValueError("unbalanced variable braces")
    numbers = set()
    for token in found:
        if not token.isascii() or not token.isdigit():
            raise ValueError("variables must be positional: {{1}}, {{2}}...")
        numbers.add(int(token))
    if numbers and numbers != set(range(1, max(numbers) + 1)):
        raise ValueError("variables must be consecutive starting at {{1}}")
    return len(numbers)


class _Model(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class TemplateBody(_Model):
    text: StrictStr = Field(min_length=1, max_length=1024)
    examples: list[StrictStr] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _examples_match_variables(self) -> "TemplateBody":
        count = placeholder_count(self.text)
        if len(self.examples) != count:
            raise ValueError(f"body.examples must have exactly {count} values")
        if any(not value.strip() or len(value) > 1024 for value in self.examples):
            raise ValueError("body.examples must be 1-1024 characters")
        return self


class TemplateButton(_Model):
    type: Literal["quick_reply"]
    text: StrictStr = Field(min_length=1, max_length=25)


class TemplateCreateRequest(_Model):
    name: StrictStr = Field(pattern=TEMPLATE_NAME_PATTERN)
    language: StrictStr = Field(pattern=TEMPLATE_LANGUAGE_PATTERN)
    category: Literal["UTILITY", "MARKETING"]
    body: TemplateBody
    footer: StrictStr | None = Field(default=None, min_length=1, max_length=60)
    buttons: list[TemplateButton] = Field(default_factory=list, max_length=10)

    @field_validator("footer")
    @classmethod
    def _footer_without_variables(cls, value: str | None) -> str | None:
        if value is not None and ("{{" in value or "}}" in value):
            raise ValueError("footer cannot contain variables")
        return value
