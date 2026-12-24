from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator


class RestoreState(BaseModel):
    """冻结预览时的共享版本及独立访问计数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0)
    total: int = Field(ge=0)
    deleted: int = Field(ge=0)
    visits: int = Field(ge=0)


class RestoreCommand(BaseModel):
    """恢复需要明确选择目标备份，并确认预览结果。"""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["incremental", "full"] = "incremental"
    confirm_overwrite: StrictBool = False
    source: UUID
    token: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: RestoreState
    confirmed: StrictBool

    @model_validator(mode="after")
    def require_confirmation(self) -> "RestoreCommand":
        if (self.mode == "full") != self.confirm_overwrite:
            raise ValueError("全量恢复需要再次确认覆盖")
        if not self.confirmed:
            raise ValueError("请确认恢复")
        return self
