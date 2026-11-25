"""记事提醒：纯站内提醒（客户明确选择不做短信/推送）。

时间口径（客户指定）：一律按**北京时间（UTC+8）**理解与存储，与服务器时区无关；
客户只说日期没说几点时，默认当天 08:00，并在回复里明确告知这是默认值。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from ..db import execute, get_db, query_all

BEIJING = timezone(timedelta(hours=8))
_FMT = "%Y-%m-%d %H:%M"
DEFAULT_HOUR = 8

# 客户原话出现这些词，视为「说了具体时刻」（用于判断是否要提示默认 8 点）
_TIME_WORD = re.compile(
    r"\d{1,2}\s*[点时]|[点时]\s*\d{1,2}|\d{1,2}:\d{2}|"
    r"上午|下午|中午|晚上|早上|凌晨|半夜|清晨|傍晚|天亮|天黑")


def now_bj() -> datetime:
    return datetime.now(BEIJING)


def now_text() -> str:
    return now_bj().strftime(_FMT)


def has_time_word(text: str) -> bool:
    return bool(_TIME_WORD.search(text or ""))


def normalize_at(text: str) -> str | None:
    """把模型给的提醒时间规范成 'YYYY-MM-DD HH:MM'；格式不合法返回 None。"""
    s = (text or "").strip()
    s = s.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T]*(\d{1,2})?:?(\d{1,2})?$", s)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    hh = int(m.group(4) or DEFAULT_HOUR)
    mi = int(m.group(5) or 0)
    try:
        dt = datetime(y, mo, d, hh, mi, tzinfo=BEIJING)
    except ValueError:
        return None
    return dt.strftime(_FMT)


def is_future(at: str) -> bool:
    try:
        return datetime.strptime(at, _FMT).replace(tzinfo=BEIJING) > now_bj()
    except ValueError:
        return False


def fmt_cn(at: str) -> str:
    """'2026-11-30 08:00' → '11月30日 08:00'（跨年时带年份）。"""
    try:
        dt = datetime.strptime(at, _FMT)
    except ValueError:
        return at
    if dt.year != now_bj().year:
        return f"{dt.year}年{dt.month}月{dt.day}日 {dt:%H:%M}"
    return f"{dt.month}月{dt.day}日 {dt:%H:%M}"


def add_reminder(user_id: int, content: str, at: str, conv_id: int | None = None) -> int:
    return execute(
        "INSERT INTO reminders (user_id, conv_id, content, remind_at, status, created_at) "
        "VALUES (?, ?, ?, ?, 'pending', ?)",
        (user_id, conv_id, (content or "").strip(), at, now_text()),
    )


def due_reminders(user_id: int) -> list[dict]:
    return [dict(r) for r in query_all(
        "SELECT id, content, remind_at FROM reminders "
        "WHERE user_id = ? AND status = 'pending' AND remind_at <= ? "
        "ORDER BY remind_at, id", (user_id, now_text()))]


def pending_reminders(user_id: int, limit: int = 20) -> list[dict]:
    return [dict(r) for r in query_all(
        "SELECT id, content, remind_at FROM reminders "
        "WHERE user_id = ? AND status = 'pending' ORDER BY remind_at, id LIMIT ?",
        (user_id, limit))]


def finish_reminder(user_id: int, rid: int) -> bool:
    # execute() 只回 lastrowid（UPDATE 不可靠），这里必须用 rowcount 判断是否真的改到了
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE reminders SET status = 'done', done_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'pending'",
            (now_text(), rid, user_id))
        return cur.rowcount > 0


def reminder_block(user_id: int) -> str:
    """注入聊天的「已记提醒」清单，让 AI 能回答「我记了哪些事」。"""
    rows = pending_reminders(user_id)
    if not rows:
        return ""
    lines = ["【客户已记的提醒（北京时间，尚未到期）】"]
    for r in rows:
        lines.append(f"- {fmt_cn(r['remind_at'])}：{r['content']}")
    return "\n" + "\n".join(lines) + "\n"


def confirm_text(content: str, at: str, stated_time: bool) -> str:
    """标准回复话术：专业、明确；默认 8 点必须告知客户。"""
    head = f"已经帮你记好了：{fmt_cn(at)}（北京时间）提醒你「{content}」。"
    if stated_time:
        return head + "到时间打开这个页面就会看到提醒。"
    return head + ("你没有说具体几点，我按当天早上 8:00 记的；"
                   "如果要换个时间，直接告诉我就行。")
