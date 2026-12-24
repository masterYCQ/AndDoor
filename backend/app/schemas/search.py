from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SearchTerm(BaseModel):
    """只接收共享目录条件，不接收个人收藏或历史。"""

    model_config = ConfigDict(extra="forbid")
    field: Literal["", "name", "ip", "port", "cat", "owner"]
    value: str = Field(min_length=1, max_length=256)


class SearchQuery(BaseModel):
    """限制一次降级检索的工作量。"""

    model_config = ConfigDict(extra="forbid")
    terms: list[SearchTerm] = Field(min_length=1, max_length=16)
