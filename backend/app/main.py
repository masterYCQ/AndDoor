from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.core.database import engine, sessions
from app.repositories.catalog import catalog
from app.schemas.catalog import Category, Preview, Replacement, Version, Website
from app.services.catalog import Conflict, preview, write


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
Key = Annotated[UUID, Header(alias="Idempotency-Key")]


def response(
    request: Request,
    data: Any = None,
    status: int = 200,
    code: str = "SUCCESS",
    message: str = "操作成功",
) -> JSONResponse:
    return JSONResponse(
        {"code": code, "message": message, "data": data, "request_id": request.state.trace},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@app.middleware("http")
async def protect(request: Request, call_next: Any) -> Any:
    request.state.trace = str(uuid4())
    if request.method not in ("GET", "HEAD"):
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            return response(request, None, 403, "ORIGIN_DENIED", "来源不受信任")
    return await call_next(request)


@app.exception_handler(Exception)
async def unexpected(request: Request, exc: Exception) -> JSONResponse:
    """全局异常边界只记录追踪号和异常类型。"""
    import logging

    logging.getLogger(__name__).error(
        "request_id=%s error=%s", request.state.trace, type(exc).__name__
    )
    return response(request, None, 500, "INTERNAL_ERROR", "服务异常，请检查数据库及迁移状态")


@app.exception_handler(Conflict)
async def conflict(request: Request, error: Conflict) -> JSONResponse:
    return response(request, None, 409, *error.args)


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, error: RequestValidationError) -> JSONResponse:
    field = str(error.errors()[0]["loc"][-1])
    return response(request, {"field": field}, 422, "INVALID_INPUT", f"请检查输入字段 {field}")


@app.get("/api/v1/catalog")
async def directory(
    request: Request, page: int = Query(1, ge=1), page_size: int = Query(200, ge=1, le=200)
) -> JSONResponse:
    async with sessions() as db:
        return response(request, await catalog(db, page, page_size))


@app.post("/api/v1/websites/preview")
async def preview_import(request: Request, batch: Preview) -> JSONResponse:
    return response(request, await preview(batch.urls))


@app.post("/api/v1/categories")
async def category(request: Request, item: Category, key: Key) -> JSONResponse:
    return response(request, {"id": await write("category", str(key), item.model_dump())}, 201)


@app.post("/api/v1/websites")
async def create(request: Request, item: Website, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("create", str(key), item.model_dump(mode="json"))}, 201
    )


@app.put("/api/v1/websites/{site_id}")
async def edit(request: Request, site_id: UUID, item: Replacement, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("edit", str(key), item.model_dump(mode="json"), str(site_id))}
    )


@app.delete("/api/v1/websites/{site_id}")
async def remove(
    request: Request, site_id: UUID, key: Key, version: int = Query(ge=1)
) -> JSONResponse:
    return response(
        request, {"id": await write("delete", str(key), {"version": version}, str(site_id))}
    )


@app.post("/api/v1/recycle-bin/{site_id}/restore")
async def restore(request: Request, site_id: UUID, item: Version, key: Key) -> JSONResponse:
    return response(
        request, {"id": await write("restore", str(key), item.model_dump(), str(site_id))}
    )


dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if dist.is_dir():
    app.mount("/", StaticFiles(directory=dist, html=True))
