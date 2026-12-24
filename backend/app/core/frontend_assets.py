import re
from os import PathLike, stat_result
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

VITE_ASSET_NAME = re.compile(r".+-[A-Za-z0-9_-]{8}\.[A-Za-z0-9]+")
IMMUTABLE_ASSET_CACHE = "public, max-age=31536000, immutable"


class FrontendAssets(StaticFiles):
    """同源提供前端产物，入口重新验证，带指纹的资源长期缓存。"""

    def file_response(
        self,
        full_path: str | PathLike[str],
        stat_result: stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        """沿用静态文件的条件响应，并对 200 和 304 使用相同缓存策略。"""
        response = super().file_response(full_path, stat_result, scope, status_code)
        path = Path(self.get_path(scope))
        filename = Path(full_path).name
        fingerprinted = (
            path.parent == Path("assets")
            and path.name == filename
            and VITE_ASSET_NAME.fullmatch(filename)
        )
        response.headers["Cache-Control"] = IMMUTABLE_ASSET_CACHE if fingerprinted else "no-cache"
        return response
