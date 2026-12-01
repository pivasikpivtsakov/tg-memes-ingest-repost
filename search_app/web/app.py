from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
import logging
from time import perf_counter

from fastapi import FastAPI, Request, Response
from starlette.exceptions import HTTPException

from search_app.config import SearchAppConfig
from search_app.routers import auth_router, pages_router, search_router
from search_app.store import Store
from search_app.web.errors import htmx_http_exception_handler

logger = logging.getLogger(__name__)


def _level_for_status(status_code: int) -> int:
    if status_code >= 500:
        return logging.ERROR
    if status_code >= 400:
        return logging.WARNING
    return logging.INFO


def create_app(config: SearchAppConfig) -> FastAPI:
    store = Store(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[dict[str, Store]]:
        await store.connect()
        try:
            yield {"store": store}
        finally:
            await store.disconnect()

    app = FastAPI(
        title="Meme search",
        lifespan=lifespan,
        exception_handlers={HTTPException: htmx_http_exception_handler},
    )

    @app.middleware("http")
    async def log_requests(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started = perf_counter()
        status_code: int | None = None
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception:
            status_code = 500
            raise
        finally:
            if status_code is not None:
                duration_ms = (perf_counter() - started) * 1000
                logger.log(
                    _level_for_status(status_code),
                    "%s %s -> %s (%.1fms)",
                    request.method,
                    request.url.path,
                    status_code,
                    duration_ms,
                    extra={"category": "http", "status_code": status_code},
                )

    app.include_router(pages_router)
    app.include_router(auth_router)
    app.include_router(search_router)
    return app
