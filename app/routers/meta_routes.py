"""站点元信息：branding / health / usage / records。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..auth import current_user, get_register_settings
from ..config import get_config
from ..db import query_all
from ..helpers import ok
from ..services.llm_client import global_llm_configured
from ..usage import get_usage
from .chat_routes import _extract_confirm  # r48：使用记录里拆掉 [[CONFIRM]] 标记，只显示干净文本

router = APIRouter(prefix="/api", tags=["meta"])


@router.get("/branding")
def branding():
    cfg = get_config()
    return ok({
        "title": cfg.site.title,
        "logo_text": cfg.site.logo_text,
        "logo_url": cfg.site.logo_url,
        "primary_color": cfg.site.primary_color,
        "footer": cfg.site.footer,
        "llm_configured": global_llm_configured(),  # 含管理页填的 Key（settings 覆盖），横幅据此判断
        "llm_mode": cfg.llm.mode,
        "register_mode": get_register_settings()["register_mode"],  # 注册页据此显示邀请码/禁用提示（不暴露邀请码本身）
    })


@router.get("/health")
def health():
    from ..db import query_one

    db_ok = True
    try:
        query_one("SELECT 1")
    except Exception:  # noqa: BLE001
        db_ok = False
    return ok({
        "db": db_ok,
        "llm_configured": global_llm_configured(),
        "llm_mode": get_config().llm.mode,
    })


@router.get("/usage")
def usage(user: dict = Depends(current_user)):
    return ok({"records": get_usage(user["id"])})


@router.get("/records")
def records(user: dict = Depends(current_user)):
    """按天聚合的使用记录：每天的聊天会话内容 + 输入/输出文件。"""
    try:
        convs = query_all(
            "SELECT id, title, created_at FROM conversations "
            "WHERE user_id = ? ORDER BY id DESC", (user["id"],))
        conv_ids = [c["id"] for c in convs]
        msgs_by_conv: dict[int, list[dict]] = {}
        if conv_ids:
            placeholders = ",".join("?" * len(conv_ids))
            for m in query_all(
                    f"SELECT id, conv_id, role, content, file_id, created_at FROM messages "
                    f"WHERE conv_id IN ({placeholders}) ORDER BY id", tuple(conv_ids)):
                msgs_by_conv.setdefault(m["conv_id"], []).append({
                    "id": m["id"], "role": m["role"],
                    "content": _extract_confirm(m["content"])[0],
                    "file_id": m["file_id"], "created_at": m["created_at"],
                })
        files = query_all(
            "SELECT id, kind, original_name, size, parent_id, created_at "
            "FROM files WHERE user_id = ? ORDER BY id DESC", (user["id"],))
    except Exception:  # noqa: BLE001 - 查询失败返回空记录，不产生 500
        import logging
        logging.getLogger(__name__).exception("加载使用记录失败")
        return ok({"days": []})

    days: dict[str, dict] = {}

    def _day(ts: str) -> str:
        return (ts or "")[:10]

    for c in convs:
        d = days.setdefault(_day(c["created_at"]), {"date": _day(c["created_at"]),
                                                    "conversations": [], "files": []})
        d["conversations"].append({
            "id": c["id"], "title": c["title"], "created_at": c["created_at"],
            "messages": msgs_by_conv.get(c["id"], []),
        })
    for f in files:
        d = days.setdefault(_day(f["created_at"]), {"date": _day(f["created_at"]),
                                                    "conversations": [], "files": []})
        d["files"].append({
            "id": f["id"], "kind": f["kind"], "name": f["original_name"],
            "size": f["size"], "parent_id": f["parent_id"], "created_at": f["created_at"],
        })

    ordered = sorted(days.values(), key=lambda d: d["date"], reverse=True)
    return ok({"days": ordered})
