import re
from urllib.parse import urlsplit

from app.schemas.search import SearchQuery, SearchTerm

MAX_SEARCH_ROWS = 5000


def _matches(row: dict[str, str], term: SearchTerm) -> bool:
    value = term.value.lower()
    field = term.field
    if field in ("cat", "owner"):
        return value in row["category" if field == "cat" else "owner"]
    url = urlsplit(row["url"])
    host = url.hostname or ""
    if field == "port":
        return value == str(
            url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        )
    if field == "ip":
        return (":" in host and value in f"[{host}]") or bool(
            re.fullmatch(r"[0-9.]+", host) and value in host
        )
    if not field and any(
        value in row[key] for key in ("url", "description", "category", "owner", "contact")
    ):
        return True
    # 全拼和首字母使用写入时持久化的检索键，不再在候选扫描中逐行生成。
    if value in row["name"] or value in row["pinyin"] or value in row["initials"]:
        return True
    # 仅按长度排除必不可能的候选，最终换位和拼写纠错仍由同一份 Fuse 规则决定。
    if not re.fullmatch("[a-z]{4,64}", value):
        return False
    distance = 2 if len(value) >= 8 else 1
    return any(
        abs(len(word) - len(value)) <= distance
        for word in re.findall("[a-z]{4,}", row["name"])
    )


def candidates(rows: list[dict[str, str]], query: SearchQuery) -> list[str] | None:
    """超出扫描预算时明确返回空值，由浏览器对完整目录检索，不能截断结果。"""
    if len(rows) > MAX_SEARCH_ROWS:
        return None
    result = []
    for row in rows:
        normalized = {key: value.lower() for key, value in row.items()}
        if all(_matches(normalized, term) for term in query.terms):
            result.append(row["id"])
    return result
