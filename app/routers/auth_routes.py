"""认证端点：注册 / 登录 / 登出 / 当前用户。

注意：路由直接返回 JSONResponse，Cookie 必须设置在返回对象本身上
（注入的 Response 参数在直接返回 Response 时不会被合并）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..auth import (COOKIE_NAME, current_user, get_register_settings,
                    hash_password, sign_session, verify_password)
from ..config import get_config
from ..db import execute, query_one
from ..helpers import fail, ok
from ..usage import log_usage

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_MAX_AGE = 7 * 24 * 3600


def _apply_session_cookie(resp, user_id: int) -> None:
    resp.set_cookie(
        key=COOKIE_NAME,
        value=sign_session(user_id),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=get_config().server.session_secure,
        path="/",
    )


@router.post("/register")
def register(payload: dict):
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    invite_code = str(payload.get("invite_code", "")).strip()
    # 收口设置：后台「注册设置」（settings 表）优先，回落 config.yaml —— 两者都改这里一处生效
    reg = get_register_settings()

    # 注册收口（收费服务必须关敞开注册）：open 自由 / invite 需邀请码 / closed 关闭
    if reg["register_mode"] == "closed":
        return fail("REGISTER_CLOSED", "当前不开放注册，请联系管理员开通账号")
    if reg["register_mode"] == "invite":
        if not reg["invite_code"]:
            return fail("REGISTER_CLOSED", "注册需要邀请码，但管理员尚未配置邀请码")
        # 不提示"邀请码错误"细节，防暴力枚举
        import hmac as _hmac
        if not invite_code or not _hmac.compare_digest(invite_code, reg["invite_code"]):
            return fail("BAD_INVITE_CODE", "邀请码无效，请向管理员索取")

    if not (2 <= len(username) <= 32):
        return fail("VALIDATION_ERROR", "用户名长度需在 2-32 个字符之间", status=422)
    if len(password) < 6:
        return fail("VALIDATION_ERROR", "密码至少 6 位", status=422)
    if query_one("SELECT id FROM users WHERE username = ?", (username,)):
        return fail("USERNAME_TAKEN", "该用户名已被注册")

    # 库里还没有管理员时，首个注册账号自动成为管理员（新部署的冷启动）
    has_admin = query_one("SELECT id FROM users WHERE role = 'admin' LIMIT 1") is not None
    role = "user" if has_admin else "admin"
    try:
        user_id = execute("INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                          (username, hash_password(password), role))
    except Exception:  # noqa: BLE001 - 并发注册撞唯一约束的兜底
        return fail("USERNAME_TAKEN", "该用户名已被注册")

    resp = ok({"user": {"id": user_id, "username": username, "role": role}})
    _apply_session_cookie(resp, user_id)
    log_usage(user_id, "register")
    return resp


@router.post("/login")
def login(payload: dict):
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    row = query_one("SELECT * FROM users WHERE username = ?", (username,))
    if row is None or not verify_password(password, row["password_hash"]):
        return fail("BAD_CREDENTIALS", "用户名或密码错误", status=401)
    if row["disabled"]:
        return fail("ACCOUNT_DISABLED", "账号已被停用，请联系管理员", status=403)
    resp = ok({"user": {"id": row["id"], "username": row["username"],
                        "role": row["role"] or "user"}})
    _apply_session_cookie(resp, row["id"])
    log_usage(row["id"], "login")
    return resp


@router.post("/logout")
def logout():
    resp = ok()
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return ok({"user": user})


@router.post("/password")
def change_password(payload: dict, user: dict = Depends(current_user)):
    """登录用户修改自己的密码（管理员与客户同一入口，需验原密码）。"""
    old_password = str(payload.get("old_password", ""))
    new_password = str(payload.get("new_password", ""))
    if len(new_password) < 6:
        return fail("VALIDATION_ERROR", "新密码至少 6 位", status=422)
    row = query_one("SELECT password_hash FROM users WHERE id = ?", (user["id"],))
    if row is None or not verify_password(old_password, row["password_hash"]):
        return fail("BAD_CREDENTIALS", "原密码不正确", status=422)
    execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user["id"]))
    log_usage(user["id"], "password_change")
    return ok({"id": user["id"]})
