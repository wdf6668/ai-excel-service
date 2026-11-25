"""FastAPI 应用装配：路由注册、静态文件、错误处理、启动初始化。"""
from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import BASE_DIR
from .helpers import install_error_handlers

log = logging.getLogger(__name__)


def create_app() -> FastAPI:
    app = FastAPI(title="AI Excel 计算服务", docs_url=None, redoc_url=None)

    # 缓存策略（r47c 多端一致）：浏览器（尤其手机端）若缓存住旧版页面/JS，
    # 会话列表等行为与服务端不一致，表现为「电脑和手机看不到互相的会话」。
    # 页面与静态资源一律 no-cache（协商缓存，改了立刻生效）；API 数据 no-store。
    @app.middleware("http")
    async def _no_stale_cache(request, call_next):
        resp = await call_next(request)
        path = request.url.path
        if path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        elif path == "/" or path.endswith(".html") or path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    # 路由
    from .routers import (admin_routes, auth_routes, chat_routes, file_routes, meta_routes,
                          reminder_routes, voice_routes)

    app.include_router(auth_routes.router)
    app.include_router(meta_routes.router)
    app.include_router(chat_routes.router)
    app.include_router(file_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(voice_routes.router)
    app.include_router(reminder_routes.router)

    install_error_handlers(app)

    # 静态前端（index.html 优先作为 / 返回）
    static_dir = BASE_DIR / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    from fastapi.responses import FileResponse

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(str(static_dir / "index.html"))

    @app.on_event("startup")
    def _startup() -> None:
        from .db import init_db
        from .services.processor import cleanup_stale_jobs

        init_db()
        cleanup_stale_jobs()
        log.info("服务初始化完成")

    return app
