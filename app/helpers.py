"""统一响应/错误结构：所有端点失败返回 {ok:false, error:{code,message}}。"""
from __future__ import annotations

import math

from fastapi import Request
from fastapi.responses import JSONResponse


def _json_safe(v):
    """响应值 → JSON 安全值：NaN/±inf→null、numpy 标量→原生类型、容器递归。

    星序列化用 allow_nan=False，响应里混进 NaN/inf 或 numpy 标量会直接 500
    （曾因上传的《各平台分润.xlsx》样本含 NaN 整个上传接口炸掉）。
    这里是所有 ok() 响应的统一出口，保证以后任何端点不再因此类值 500。
    """
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    if hasattr(v, "item") and hasattr(v, "dtype"):  # numpy 标量（int64/float64/…）
        try:
            return _json_safe(v.item())
        except Exception:  # noqa: BLE001 - 兜底转文本，绝不让序列化炸
            return str(v)
    return v


def ok(data: dict | None = None) -> JSONResponse:
    body = {"ok": True}
    if data:
        body.update(data)
    return JSONResponse(_json_safe(body))


def err(code: str, message: str, status: int = 200, detail: str = "") -> JSONResponse:
    error = {"code": code, "message": message}
    if detail:
        error["detail"] = detail
    return JSONResponse(status_code=status, content={"ok": False, "error": error})


# 路由层统一使用的失败响应别名
fail = err


class BizError(Exception):
    """业务错误：在路由里捕获后转成结构化响应，不产生 500。"""

    def __init__(self, code: str, message: str, status: int = 200, detail: str = ""):
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail
        super().__init__(message)


def install_error_handlers(app) -> None:
    from fastapi import HTTPException
    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(HTTPException)
    async def _http_exc(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            return err(detail.get("code", "ERROR"), detail.get("message", "请求失败"),
                       status=exc.status_code, detail=str(detail.get("detail", "")))
        return err("HTTP_ERROR", str(detail), status=exc.status_code)

    @app.exception_handler(BizError)
    async def _biz_exc(request: Request, exc: BizError):
        return err(exc.code, exc.message, status=exc.status, detail=exc.detail)

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(request: Request, exc: RequestValidationError):
        return err("VALIDATION_ERROR", "请求参数不正确", status=422)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        import logging

        logging.getLogger(__name__).exception("未处理异常: %s %s", request.url.path, exc)
        return err("INTERNAL_ERROR", "服务器内部错误，请稍后重试", status=500)
