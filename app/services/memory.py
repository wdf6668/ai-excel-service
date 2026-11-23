"""会话级记忆：每个会话独立沉淀自己的口径/偏好/术语映射，**不跨会话互通**。

设计原则（v10 起）：
- 记忆按 conv_id 隔离：新会话是全新的，看不到其它会话的记忆（客户明确要求：
  「新会话不应该有老会话的记忆，他应该是新的」）；风格/规则由系统提示词统一，
  不依赖记忆，所以各会话行为风格一致；
- 旧版跨会话记忆（conv_id=NULL）保留在库里不删，但**不再注入任何会话**；
- 只存「本会话下次还会用到的确定口径」；禁止一次性数字结果（金额/行数）；
- 注入聊天与处理提示词；客户说「记住…/忘掉…」→ [[MEMORIZE]]/[[FORGET]] 增删；
- 处理成功后自动沉淀（后台线程，不阻塞交付）；
- 全程 best-effort：任何失败只记日志，绝不影响主流程（记忆是增强）。
"""
from __future__ import annotations

import logging
import re
import threading

from ..db import execute, query_all

log = logging.getLogger(__name__)

MAX_ENTRIES = 30        # 每客户记忆条数上限（超了丢最旧）
MAX_TOTAL_CHARS = 6000  # 记忆注入 prompt 的总字数上限（防超长）


def _norm(s: str) -> str:
    """记忆条目规范化：去多余空白、去列表符号前缀。"""
    return re.sub(r"\s+", " ", str(s or "")).strip().lstrip("-·• ").strip()


def load_entries(user_id: int, conv_id: int | None = None) -> list[str]:
    """读取该客户在**指定会话**的记忆条目（按写入时间升序）。

    v10 起按会话隔离：conv_id 为空直接返回空（旧全局记忆不再注入任何会话）。
    任何失败返回空列表。
    """
    if conv_id is None:
        return []
    try:
        rows = query_all(
            "SELECT content FROM user_memories WHERE user_id = ? AND conv_id = ? "
            "ORDER BY id ASC",
            (user_id, int(conv_id)))
        out: list[str] = []
        total = 0
        for r in rows:
            item = _norm(r["content"])
            if not item:
                continue
            if total + len(item) > MAX_TOTAL_CHARS:  # 超长时后面的丢掉（保最旧的先用）
                break
            out.append(item)
            total += len(item)
        return out
    except Exception:  # noqa: BLE001 - 记忆是增强，读失败不阻断
        log.exception("记忆读取失败 uid=%s", user_id)
        return []


def _core(s: str) -> str:
    """去重比较用的规范化核心：只留中英文与数字，再去掉系词/连接字
    （「A=B」「A是B的简称」→ 同一核心串，视为同一条；仅用于比较，存的原文不动）。"""
    t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", s)
    return re.sub(r"[是指为称即作叫算等于]", "", t)


def _rewrite(user_id: int, conv_id: int, entries: list[str]) -> None:
    """整表重写**该会话**的记忆（小表、并发可忽略）。超上限丢最旧。"""
    entries = [e for e in map(_norm, entries) if e]
    # 去重：核心串相同/互相包含视为同一条（保留先出现的）
    dedup: list[str] = []
    cores: list[str] = []
    for e in entries:
        c = _core(e)
        if not c or any(c in x or x in c for x in cores):
            continue
        dedup.append(e)
        cores.append(c)
    while len(dedup) > MAX_ENTRIES:
        dedup.pop(0)
    execute("DELETE FROM user_memories WHERE user_id = ? AND conv_id = ?",
            (user_id, int(conv_id)))
    for e in dedup:
        execute("INSERT INTO user_memories (user_id, conv_id, content) VALUES (?, ?, ?)",
                (user_id, int(conv_id), e))


def add_entries(user_id: int, items: list[str], conv_id: int | None = None) -> int:
    """追加**本会话**记忆条目（自动去重、封顶）。返回净新增条数；失败返回 0。"""
    if conv_id is None:
        return 0
    try:
        before = load_entries(user_id, conv_id)
        merged = before + [_norm(i) for i in items]
        _rewrite(user_id, conv_id, merged)
        after = load_entries(user_id, conv_id)
        return max(len(after) - len(before), 0)
    except Exception:  # noqa: BLE001
        log.exception("记忆写入失败 uid=%s conv=%s items=%s", user_id, conv_id, items)
        return 0


def forget_entries(user_id: int, keywords: list[str], conv_id: int | None = None) -> int:
    """删除**本会话**里包含任一关键词的记忆条目。返回删除条数。"""
    if conv_id is None:
        return 0
    try:
        before = load_entries(user_id, conv_id)
        kws = [_norm(k) for k in keywords if _norm(k)]
        after = [e for e in before if not any(k in e for k in kws)]
        if len(after) == len(before):
            return 0
        _rewrite(user_id, conv_id, after)
        return len(before) - len(after)
    except Exception:  # noqa: BLE001
        log.exception("记忆删除失败 uid=%s conv=%s kws=%s", user_id, conv_id, keywords)
        return 0


def memory_block(user_id: int, conv_id: int | None = None) -> str:
    """生成注入提示词的**本会话**记忆段（无记忆/无会话返回 ""，保证零变化）。永不抛异常。"""
    try:
        entries = load_entries(user_id, conv_id)
    except Exception:  # noqa: BLE001 - load_entries 已兜底，这里再保险
        return ""
    if not entries:
        return ""
    body = "\n".join(f"- {e}" for e in entries)
    return ("\n【本会话记忆（本会话内已确认的口径与教训，回答与生成代码要遵守；"
            "别的会话的记忆不可见；客户本次需求明确改口的，以本次为准）】\n" + body + "\n")


# —— 自动沉淀：处理成功/失败后，从「需求+结果」提炼本会话仍有用的口径与教训 ——
_EXTRACT_SYSTEM = (
    "你是会话记忆整理员。从「本次处理需求」与「处理结果」中提取"
    "**本会话后续仍然有用的条目**，每条一行、一行一条，最多 3 条，分两类：\n"
    "- 以「口径：」开头——确定的业务口径：术语/简称映射（例：口径：捷付通=河南捷付通"
    "商贸有限公司的简称）、该客户常用的匹配列/统计规则、客户明确表达的偏好。\n"
    "- 以「教训：」开头——本次执行踩过的坑与正确做法（例：教训：该客户名单只有客户"
    "名称列，比对要先按客户名称到文件B查所属代理商名称，不能在名单里找代理商列）。"
    "处理失败时重点提取教训：写清错在哪、下次正确的做法是什么，让同类任务不再重犯。\n"
    "禁止记的：一次性数字结果（金额/行数/排名）、只在本次有效的临时信息、"
    "服务器路径、猜测或未被本次执行证实的东西；"
    "**表结构/表头/列清单**（结构以每次实查为准，客户改表后记忆就过时，会误导）；"
    "**某列的必填约束**（「X列只能填…」「收支仅取…不能留空」这类一律不记——"
    "留空与否永远以客户当次指令为准，记了会变成压客户的伪圣旨）；"
    "失败原因若与代码/口径无关"
    "（需要客户确认、AI 未开通、没有上传文件），不要记。\n"
    "每条必须是自足的一句话（10~60字），以「口径：」或「教训：」开头，"
    "不带列表符号以外的装饰。没有值得记的就只输出一行：无"
)


def extract_async(user_id: int, instruction: str, summary: str,
                  error: str | None = None, conv_id: int | None = None) -> None:
    """处理结束（成功或失败）后在后台线程沉淀**本会话**记忆（不阻塞交付；失败只记日志）。

    error 非空=失败任务：从错误与需求中提取「教训」类记忆（同类错误不再犯）。
    conv_id 为空则不沉淀（记忆必须归属某个会话）。"""
    if conv_id is None:
        return

    def _worker() -> None:
        try:
            from .llm_client import llm_chat, resolve_user_llm

            llm_cfg = resolve_user_llm(user_id)
            if llm_cfg is None:
                return
            existing = load_entries(user_id, conv_id)
            if error:
                user = ("【本次处理需求】\n" + (instruction or "")[:1500] +
                        "\n\n【本次处理失败信息】\n" + str(error)[:800] +
                        "\n\n【处理结果】\n失败（未产出可用结果）")
            else:
                user = ("【本次处理需求】\n" + (instruction or "")[:1500] +
                        "\n\n【处理成功摘要】\n" + (summary or "")[:800])
            if existing:
                user += ("\n\n【已有记忆（禁止重复记录）】\n" +
                         "\n".join(f"- {e}" for e in existing[:30]))
            user += "\n\n请输出要新增的记忆（最多 3 条，每条一行以 - 开头），没有则输出「无」。"
            reply = llm_chat(
                [{"role": "system", "content": _EXTRACT_SYSTEM},
                 {"role": "user", "content": user}],
                purpose="chat", llm_cfg=llm_cfg, user_id=user_id)
            items = [ln.strip() for ln in (reply or "").splitlines()
                     if ln.strip().startswith(("-", "·", "•"))]
            items = [_norm(i) for i in items if _norm(i) and _norm(i) != "无"][:3]
            if items:
                added = add_entries(user_id, items, conv_id)
                log.info("记忆自动沉淀 uid=%s conv=%s 新增=%s %s",
                         user_id, conv_id, added, items)
        except Exception:  # noqa: BLE001 - 沉淀是增强，失败不影响任何流程
            log.exception("记忆自动沉淀失败 uid=%s", user_id)

    threading.Thread(target=_worker, daemon=True).start()
