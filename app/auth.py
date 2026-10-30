"""认证：pbkdf2 密码哈希（stdlib）+ HMAC 签名会话 Cookie（无状态，7 天）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time

from fastapi import Cookie, Depends, HTTPException

from .config import BASE_DIR

SECRET_PATH = BASE_DIR / "data" / "secret_key"
SESSION_TTL = 7 * 24 * 3600  # 7 天
PBKDF2_ROUNDS = 260_000
COOKIE_NAME = "session"
REGISTER_MODES = ("open", "invite", "closed")

_secret: bytes | None = None


def get_register_settings() -> dict:
    """注册收口设置：settings 表 register_settings 覆盖 config.yaml（同统一API的覆盖语义）。

    返回 {"register_mode": open|invite|closed, "invite_code": str, "source": settings|config_file}。
    注册页/branding/注册接口三处共用，保证后台改了立即全局生效。
    """
    from .config import get_config
    from .db import get_setting

    base = get_config().server
    mode, code, source = base.register_mode, base.invite_code, "config_file"
    raw = get_setting("register_settings", "")
    if raw:
        try:
            ov = json.loads(raw or "{}") or {}
        except ValueError:
            ov = {}
        if ov.get("register_mode") in REGISTER_MODES:
            mode = ov["register_mode"]
            source = "settings"
        if isinstance(ov.get("invite_code"), str):
            code = ov["invite_code"].strip()
    if mode not in REGISTER_MODES:
        mode = "open"
    return {"register_mode": mode, "invite_code": code, "source": source}


def _get_secret() -> bytes:
    global _secret
    if _secret is not None:
        return _secret
    if SECRET_PATH.exists():
        _secret = SECRET_PATH.read_bytes().strip()
    else:
        _secret = secrets.token_hex(32).encode()
        SECRET_PATH.parent.mkdir(exist_ok=True)
        SECRET_PATH.write_bytes(_secret)
        try:
            os.chmod(SECRET_PATH, 0o600)  # Windows 下可能不生效，忽略
        except OSError:
            pass
    return _secret


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, expected = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(dk.hex(), expected)
    except (ValueError, TypeError):
        return False  # 兜底：格式异常视为校验失败，不抛错


def sign_session(user_id: int) -> str:
    exp = int(time.time()) + SESSION_TTL
    payload = base64.urlsafe_b64encode(f"{user_id}|{exp}".encode()).decode()
    sig = hmac.new(_get_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session(token: str) -> int | None:
    """校验会话 token，有效返回 user_id，无效返回 None（不抛异常）。"""
    try:
        payload, sig = token.rsplit(".", 1)
        expect = hmac.new(_get_secret(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return None
        raw = base64.urlsafe_b64decode(payload.encode()).decode()
        user_id_s, exp_s = raw.split("|", 1)
        if int(exp_s) < time.time():
            return None
        return int(user_id_s)
    except (ValueError, TypeError, KeyError):
        return None


def current_user(session: str | None = Cookie(default=None, alias=COOKIE_NAME)) -> dict:
    """FastAPI 依赖：从 Cookie 解析当前用户，无效/被停用均抛 401 结构化错误。"""
    if not session:
        raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "请先登录"})
    user_id = verify_session(session)
    if user_id is None:
        raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "登录已过期，请重新登录"})
    from .db import query_one

    row = query_one("SELECT id, username, role, disabled, created_at FROM users WHERE id = ?", (user_id,))
    if row is None:
        raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "账号不存在"})
    if row["disabled"]:
        # 已停用账号：已有 Cookie 立即失效（不只是挡住新登录）
        raise HTTPException(status_code=401, detail={"code": "UNAUTHENTICATED", "message": "账号已被停用，请联系管理员"})
    return {"id": row["id"], "username": row["username"],
            "role": row["role"] or "user", "created_at": row["created_at"]}


def current_admin(user: dict = Depends(current_user)) -> dict:
    """FastAPI 依赖：管理后台鉴权，非管理员抛 403。"""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "需要管理员权限"})
    return user
