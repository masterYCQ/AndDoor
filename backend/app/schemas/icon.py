"""手动图标取景参数与共享团队图标库目录。"""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class IconCrop(BaseModel):
    """坐标表示裁切框在可移动范围中的百分比，缩放以完整短边为基准。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    x: int = Field(default=50, ge=0, le=100)
    y: int = Field(default=50, ge=0, le=100)
    zoom: int = Field(default=100, ge=100, le=400)


class TeamIcon(BaseModel):
    """团队图标库条目仅引用共享图标文件，不复制对象内容。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    name: str = Field(min_length=1, max_length=40)
    file_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    created_at: str = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def usable_name(cls, value: str) -> str:
        name = value.strip()
        if not name or any(ord(character) < 32 for character in name):
            raise ValueError("图标库名称不能为空或包含控制字符")
        return name


class TeamIcons(BaseModel):
    """完整目录随共享设置保存，修改在目录写锁内替换整份文档。"""

    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0)
    entries: list[TeamIcon] = Field(default_factory=list, max_length=200)
