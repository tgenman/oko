"""Durable initial-history selection, independent from processing and reading."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class InitialHistory(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mode: Literal['count'] = 'count'
    count: int = Field(default=20, ge=1, lt=10**4096)

    @field_validator('count', mode='before')
    @classmethod
    def exact_integer(cls, value: Any) -> Any:
        # Browsers transport integers beyond JSON's exact range as decimal text.
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return value
