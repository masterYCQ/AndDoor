"""离线分类规则仅匹配清单中的文字。"""

import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Condition(BaseModel):
    """限制正则语法为固定长度匹配、锚点及字符类，排除回溯量词。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    field: Literal["name", "description", "url"]
    mode: Literal["keyword", "regex"]
    text: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def check_expression(self) -> Self:
        if self.mode == "regex":
            if re.search(r"[()*+?{}|]|\\(?![dDsSwW.\[\]\\^$-])", self.text):
                raise ValueError("正则不支持分组、量词、分支和反向引用")
            try:
                expression = re.compile(self.text, re.IGNORECASE)
            except re.error as exc:
                raise ValueError("正则格式错误") from exc
            if expression.search(""):
                raise ValueError("正则不能匹配空文本")
        return self


class ClassificationRule(BaseModel):
    """依数组顺序优先匹配，条件可选择全部或任一命中。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    enabled: bool
    category_id: str = Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    match: Literal["all", "any"]
    conditions: list[Condition] = Field(min_length=1, max_length=5)
