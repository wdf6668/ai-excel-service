"""记事提醒台账：每个会话一个 Excel（会话隔离），记录全部提醒与状态。

客户要求：在哪个会话说的，就在哪个会话生成/更新台账；会话之间互不可见。
客户打开台账能看到：记了什么内容、什么时候提醒、哪些已经提醒过。
"""
from __future__ import annotations

import uuid
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ..config import BASE_DIR
from ..db import execute, query_all, query_one

LEDGER_NAME = "提醒台账.xlsx"
_HEADERS = ["序号", "记录时间", "提醒时间", "提醒内容", "状态", "已提醒时间"]


def _ensure_file(user_id: int, conv_id: int) -> dict:
    """取该会话的台账文件记录；不存在则建记录 + 目录。返回 {id, stored_path}。"""
    row = query_one(
        "SELECT id, stored_path FROM files WHERE user_id=? AND conv_id=? "
        "AND original_name=? ORDER BY id LIMIT 1",
        (user_id, conv_id, LEDGER_NAME))
    if row:
        path = Path(BASE_DIR) / row["stored_path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        return {"id": row["id"], "stored_path": path}
    rel = (Path("data") / "users" / str(user_id) / "files" / uuid.uuid4().hex
           / LEDGER_NAME).as_posix()
    (Path(BASE_DIR) / rel).parent.mkdir(parents=True, exist_ok=True)
    fid = execute(
        "INSERT INTO files (user_id, kind, original_name, stored_path, size, status, "
        "meta_json, conv_id) VALUES (?, 'output', ?, ?, 0, 'ok', '{}', ?)",
        (user_id, LEDGER_NAME, rel, conv_id))
    return {"id": fid, "stored_path": Path(BASE_DIR) / rel}


def sync_ledger(user_id: int, conv_id: int | None) -> None:
    """按当前提醒数据重写该会话的台账（调用方负责 try/except，绝不阻断主流程）。"""
    if not conv_id:
        return  # 没有会话归属不建文件，避免主视图里窜数据
    rows = [dict(r) for r in query_all(
        "SELECT content, remind_at, status, created_at, done_at FROM reminders "
        "WHERE user_id=? AND conv_id=? ORDER BY remind_at, id", (user_id, int(conv_id)))]
    info = _ensure_file(user_id, int(conv_id))

    wb = Workbook()
    ws = wb.active
    ws.title = "提醒台账"
    ws.append(_HEADERS)
    head_fill = PatternFill("solid", fgColor="2563EB")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center")
    for i, r in enumerate(rows, 1):
        ws.append([i, r["created_at"], r["remind_at"], r["content"],
                   "已提醒" if r["status"] == "done" else "待提醒",
                   r["done_at"] or ""])
        if r["status"] == "done":
            for c in ws[ws.max_row]:
                c.font = Font(color="16A34A")
    widths = [6, 20, 18, 40, 10, 20]
    for idx, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(vertical="center", wrap_text=(c.column == 4))
    ws.freeze_panes = "A2"

    wb.save(info["stored_path"])
    execute("UPDATE files SET size=? WHERE id=?",
            (info["stored_path"].stat().st_size, info["id"]))
