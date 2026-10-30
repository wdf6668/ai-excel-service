"""使用记录统一入口。"""
from __future__ import annotations

import json
import logging

from .db import execute, query_all

log = logging.getLogger(__name__)


def log_usage(user_id: int, action: str, detail: dict | None = None) -> None:
    try:
        execute("INSERT INTO usage_logs (user_id, action, detail_json) VALUES (?, ?, ?)",
                (user_id, action, json.dumps(detail or {}, ensure_ascii=False)))
    except Exception:  # noqa: BLE001 - 日志失败绝不影响业务
        log.exception("写入使用记录失败")


def add_tokens(user_id: int, n: int) -> None:
    """累加该用户的 TOKEN 用量（LLM 响应 usage 后调用；失败绝不影响业务）。"""
    try:
        execute("UPDATE users SET tokens_used = tokens_used + ? WHERE id = ?",
                (int(n), user_id))
    except Exception:  # noqa: BLE001 - 计数失败不阻断聊天/处理
        log.exception("累加 TOKEN 用量失败 user=%s", user_id)


def get_usage(user_id: int, limit: int = 100) -> list[dict]:
    rows = query_all(
        "SELECT action, detail_json, created_at FROM usage_logs "
        "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
    out = []
    for r in rows:
        try:
            detail = json.loads(r["detail_json"])
        except (json.JSONDecodeError, TypeError):
            detail = {}
        out.append({"action": r["action"], "detail": detail, "created_at": r["created_at"]})
    return out
