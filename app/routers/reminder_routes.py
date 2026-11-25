"""记事提醒端点：到期查询 + 标记已知晓（纯站内提醒，不做外部推送）。"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from ..auth import current_user
from ..db import query_one
from ..helpers import fail, ok
from ..services.reminder import due_reminders, finish_reminder
from ..services.reminder_ledger import sync_ledger

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["reminder"])


@router.get("/reminders/due")
def list_due(user=Depends(current_user)):
    """返回当前用户已到期、尚未点「知道了」的提醒（北京时间判定）。"""
    return ok({"reminders": due_reminders(user["id"])})


@router.post("/reminders/{rid}/done")
def done(rid: int, user=Depends(current_user)):
    row = query_one("SELECT conv_id FROM reminders WHERE id=? AND user_id=?",
                    (rid, user["id"]))
    if not finish_reminder(user["id"], rid):
        return fail("NOT_FOUND", "这条提醒不存在或已经处理过了")
    try:
        sync_ledger(user["id"], row["conv_id"] if row else None)  # 台账状态同步为已提醒
    except Exception:  # noqa: BLE001
        log.exception("提醒台账更新失败 uid=%s rid=%s", user["id"], rid)
    return ok({"done": True})
