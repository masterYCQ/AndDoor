"""R03 网站名称拼音检索键：写入时生成并持久化到 websites.pinyin/initials，历史值由 0018 迁移补齐。"""

from functools import lru_cache

from pypinyin import Style, lazy_pinyin


@lru_cache(maxsize=4096)
def search_keys(name: str) -> tuple[str, str]:
    """按完整名称识别多音词，保留原英文缩写和数字；新增、改名、导入与恢复均以本函数结果为准。"""

    def convert(style: Style) -> str:
        parts = lazy_pinyin(name, style=style)
        return "".join(char.lower() for part in parts for char in part if char.isalnum())

    return convert(Style.NORMAL), convert(Style.FIRST_LETTER)
