"""LLM 客户端：api/mock/file 三分支，key 空 → LLMError(LLM_NOT_CONFIGURED)。"""
from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

import httpx

from ..config import LLMConfig, get_config

log = logging.getLogger(__name__)


class LLMError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


MOCK_REPLY = (
    "（mock 模式）已收到你的请求。当前为通路测试模式，未调用真实大模型。"
    "请在 config.yaml 填写 LLM 配置后切换 mode: api。"
)

# ---------- 推理模型适配（如 agnes-3.0-pro / deepseek-reasoner / o1 系列） ----------
# 推理模型先输出 reasoning_content（思考），思考 token 与正文共用 max_tokens 预算；
# 预算不足时它会把预算全部花在思考上、正文为空（finish_reason=length）。
# 线上实测 agnes-3.0-pro：4096/8192/16384 均正文 0 字，32768 稳定产出完整正文。
REASONING_MAX_TOKENS = 32768
_REASONING_HINTS = ("pro", "reasoner", "reasoning", "thinking", "o1", "o3", "o4", "r1")


def _is_reasoning_model(name: str) -> bool:
    """按模型名粗判是否推理模型（宁多判：预算只是上限，非推理模型不会因此变慢）。"""
    n = (name or "").lower()
    return any(h in n for h in _REASONING_HINTS)


def _effective_max_tokens(cfg: LLMConfig) -> int:
    """推理模型给足输出预算，普通模型沿用配置值（max_tokens 是上限，不会白花钱）。"""
    base = int(getattr(cfg, "max_tokens", 4096) or 4096)
    if _is_reasoning_model(getattr(cfg, "model_name", "")):
        return max(base, REASONING_MAX_TOKENS)
    return base


def _quota_error(body: str) -> LLMError | None:
    """服务商 403 余额不足 → 结构化错误（避免用户以为是 Key 或代码坏了）。"""
    low = body.lower()
    if "insufficient" in low or "quota" in low or "balance" in low:
        return LLMError("LLM_QUOTA", f"大模型账户余额不足，请到服务商充值后再用：{body[:200]}")
    return None


def _read_file_script(path_str: str) -> str:
    path = Path(path_str)
    if not path.is_absolute():
        from ..config import BASE_DIR

        path = BASE_DIR / path
    if not path.exists():
        raise LLMError("MOCK_SCRIPT_MISSING", f"mode=file 配置的脚本不存在：{path}")
    return path.read_text(encoding="utf-8")


def _merge_global_llm() -> LLMConfig:
    """统一 API 配置 = config.yaml 基础 + settings 表 llm_global 覆盖（非空字段覆盖）。"""
    from ..db import get_setting

    base = get_config().llm
    raw = get_setting("llm_global", "")
    if not raw:
        return base
    try:
        ov = json.loads(raw) or {}
    except ValueError:
        log.warning("settings llm_global JSON 解析失败，回落 config.yaml 配置")
        return base
    fields = {k: str(ov[k]).strip() for k in ("api_base_url", "model_name", "api_key")
              if isinstance(ov.get(k), str) and str(ov[k]).strip()}
    return replace(base, **fields) if fields else base


def global_llm_configured() -> bool:
    """站点统一 API 是否可用（config.yaml + settings.llm_global 合并口径）。

    与 resolve_user_llm 的 global 分支同源；branding/health 用它，保证「管理页填了 Key」
    后首页横幅立即消失（否则只读 config.yaml 会误报未配置）。
    """
    return _merge_global_llm().configured


def resolve_user_llm(user_id: int) -> LLMConfig | None:
    """解析该用户生效的 LLM 配置；返回 None = 未开通（聊天/处理会被门禁拦截）。

    - file/mock 模式：不走公网 API 无费用，直接放行；
    - admin：豁免开通检查，直接用统一配置；
    - global：统一 API（settings llm_global 覆盖 config.yaml），未配置统一 API 视为未开通；
    - custom：该客户单独 API（users.llm_config，api_key 必填，base/model 回落统一配置）；
    - none（默认）：未开通。
    """
    from ..db import query_one

    base = get_config().llm
    if base.mode in ("file", "mock"):
        return base

    user = query_one("SELECT role, llm_mode, llm_config FROM users WHERE id = ?", (user_id,))
    if user is None:
        return None
    if user["role"] == "admin":
        return _merge_global_llm()

    mode = user["llm_mode"] or "none"
    if mode == "global":
        cfg = _merge_global_llm()
        return cfg if cfg.configured else None
    if mode == "custom":
        try:
            own = json.loads(user["llm_config"] or "{}") or {}
        except ValueError:
            log.warning("user %s llm_config JSON 解析失败", user_id)
            return None
        api_key = str(own.get("api_key", "")).strip()
        if not api_key:
            return None  # 单独 API 没填 key = 未开通
        merged = _merge_global_llm()
        return replace(
            merged,
            api_base_url=str(own.get("api_base_url", "")).strip() or merged.api_base_url,
            model_name=str(own.get("model_name", "")).strip() or merged.model_name,
            api_key=api_key,
        )
    return None


def _token_quota(user_id: int | None) -> tuple[str, int, int]:
    """查该用户的 TOKEN 配额状态：(role, tokens_used, token_limit)。无 user_id 返回全 0。"""
    if not user_id:
        return "user", 0, 0
    from ..db import query_one

    row = query_one("SELECT role, tokens_used, token_limit FROM users WHERE id = ?", (user_id,))
    if row is None:
        return "user", 0, 0
    return (row["role"] or "user"), int(row["tokens_used"]), int(row["token_limit"])


def _record_tokens(user_id: int | None, usage) -> int:
    """把本次响应的 usage 求和累加到该用户用量，返回本次 TOKEN 数（解析失败返回 0）。"""
    if not user_id or not isinstance(usage, dict):
        return 0
    try:
        total = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        return 0
    if total > 0:
        from ..usage import add_tokens

        add_tokens(user_id, total)
    return total


def llm_chat(messages: list[dict], purpose: str = "chat", llm_cfg: LLMConfig | None = None,
             user_id: int | None = None, attempts: int = 2) -> str:
    """调用 LLM 返回纯文本。purpose=code 时 file 模式返回脚本内容。

    llm_cfg=按用户解析出的独立配置（resolve_user_llm）；缺省回落全局配置。
    user_id=调用者（用于 TOKEN 计数与限额：管理员豁免，普通用户用满自动停）。
    attempts=总尝试次数（默认 2=首次+1 次瞬时重试）；attempts=1 表示超时即止不重试
    ——深思等 fail-open 场景用：宁可少核对一轮直接放行，也不让客户为重试白等 30s。
    """
    cfg = llm_cfg or get_config().llm

    if cfg.mode == "mock":
        if purpose == "code":
            raise LLMError(
                "MOCK_NO_CODE",
                "mock 模式不生成处理代码，请将 config.yaml 的 llm.mode 改为 file（本地脚本）或 api（真实模型）",
            )
        return MOCK_REPLY

    if cfg.mode == "file":
        # 离线验证：处理请求时用本地脚本替代 LLM 生成的代码
        if purpose == "code":
            return _read_file_script(cfg.mock_script_path)
        return "（file 模式）已收到你的消息。选择文件并提交处理时，将用本地脚本替代大模型生成计算代码。"

    # mode == api
    if not cfg.configured:
        raise LLMError(
            "LLM_NOT_CONFIGURED",
            "尚未配置大模型接口，请在 config.yaml 填写 llm.api_base_url / model_name / api_key",
        )

    # TOKEN 限额：调用前检查，用满直接停（管理员豁免，与 AI 开通豁免同口径）
    role, used, limit = _token_quota(user_id)
    if role != "admin" and limit > 0 and used >= limit:
        raise LLMError(
            "TOKEN_LIMIT_EXCEEDED",
            f"该账号 TOKEN 用量已达上限（{used}/{limit}），已自动停用 AI，请联系管理员调整额度",
        )

    url = cfg.api_base_url.rstrip("/") + "/chat/completions"
    max_tokens = _effective_max_tokens(cfg)  # 推理模型自动放大输出预算
    payload = {
        "model": cfg.model_name,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {cfg.api_key}"}

    last_err: str = ""
    for attempt in range(max(attempts, 1)):  # 默认首次+一次瞬时错误重试；attempts=1 即超时即止
        try:
            payload["max_tokens"] = max_tokens  # 思考占满预算时下一轮可能已翻倍
            resp = httpx.post(url, json=payload, headers=headers, timeout=cfg.timeout)
            # 408/429/499/5xx = 瞬时故障可重试；其余 4xx（如 key 无效）重试无意义
            if resp.status_code in (408, 429, 499) or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
                log.warning("LLM 调用瞬时失败(第%d次)：%s", attempt + 1, last_err)
                continue  # 重试一次
            if resp.status_code != 200:
                # 403 余额不足单独识别；其余 4xx（如 key 无效）不重试
                if resp.status_code == 403:
                    quota = _quota_error(resp.text[:400])
                    if quota:
                        raise quota
                raise LLMError("LLM_API_ERROR", f"大模型接口返回 {resp.status_code}：{resp.text[:300]}")
            data = resp.json()
            choice = data["choices"][0]
            msg = choice.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                reasoning = msg.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning.strip():
                    # 推理模型把预算全花在思考上（finish_reason=length）：翻倍预算再试一次
                    last_err = (f"模型思考占满输出预算（max_tokens={max_tokens}，"
                                f"finish_reason={choice.get('finish_reason')}），未产出正文")
                    log.warning("LLM 思考占满预算(第%d次)：%s", attempt + 1, last_err)
                    if attempt + 1 < max(attempts, 1) and max_tokens < 65536:
                        max_tokens = min(max_tokens * 2, 65536)
                        continue
                    raise LLMError("LLM_REASONING_OVERFLOW",
                                   "模型思考过长，输出预算被思考占满，未返回正文；"
                                   "请重试一次，或改用非推理模型（如 flash）")
                raise LLMError("LLM_EMPTY_REPLY", "大模型返回了空内容，请重试")
            # TOKEN 计数：累加本次用量；首次达到上限记一条使用记录便于追溯
            total = _record_tokens(user_id, data.get("usage"))
            if (user_id and role != "admin" and limit > 0
                    and used < limit <= used + total):
                from ..usage import log_usage

                log_usage(user_id, "token_limit_hit",
                          {"tokens_used": used + total, "token_limit": limit})
            return content
        except LLMError:
            raise
        except httpx.TimeoutException:
            last_err = f"请求超时（{cfg.timeout}s）"
            log.warning("LLM 调用超时(第%d次)", attempt + 1)
        except httpx.HTTPError as e:
            last_err = f"网络错误：{e}"
            log.warning("LLM 网络错误(第%d次)：%s", attempt + 1, e)
        except (KeyError, IndexError, ValueError) as e:
            raise LLMError("LLM_BAD_RESPONSE", f"大模型返回格式异常：{e}")

    # 兜底：两次都失败（429/超时），返回友好结构化错误
    raise LLMError("LLM_UNAVAILABLE", f"大模型暂时不可用（{last_err}），请稍后重试")


def llm_chat_stream(messages: list[dict], purpose: str = "chat",
                    llm_cfg: LLMConfig | None = None,
                    user_id: int | None = None):
    """流式版 llm_chat（语音/流式聊天专用，旧 llm_chat 原样保留作兜底）。

    生成器：每次 yield {"delta": 增量文本}；正常结束再 yield {"done": True}。
    失败语义与 llm_chat 一致（抛 LLMError，同一套错误码与 TOKEN 限额）：
    - 尚未吐出任何 delta 前的瞬时错误（408/429/499/5xx/超时/网络）自动重试一次；
    - 已吐出 delta 后中断 → 抛 LLM_STREAM_INTERRUPTED（不可重试，避免拼接出错误内容）；
    - 网关 stream_options 的 usage 在结束时随事件给出并计入 TOKEN 用量。
    """
    cfg = llm_cfg or get_config().llm

    if cfg.mode == "mock":
        if purpose == "code":
            raise LLMError("MOCK_NO_CODE", "mock 模式不生成处理代码")
        yield {"delta": MOCK_REPLY}
        yield {"done": True}
        return
    if cfg.mode == "file":
        yield {"delta": ("（file 模式）已收到你的消息。选择文件并提交处理时，"
                         "将用本地脚本替代大模型生成计算代码。" if purpose != "code"
                         else _read_file_script(cfg.mock_script_path))}
        yield {"done": True}
        return

    if not cfg.configured:
        raise LLMError(
            "LLM_NOT_CONFIGURED",
            "尚未配置大模型接口，请在 config.yaml 填写 llm.api_base_url / model_name / api_key",
        )

    role, used, limit = _token_quota(user_id)
    if role != "admin" and limit > 0 and used >= limit:
        raise LLMError(
            "TOKEN_LIMIT_EXCEEDED",
            f"该账号 TOKEN 用量已达上限（{used}/{limit}），已自动停用 AI，请联系管理员调整额度",
        )

    url = cfg.api_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.model_name,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": _effective_max_tokens(cfg),  # 推理模型自动放大输出预算
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    headers = {"Authorization": f"Bearer {cfg.api_key}"}
    timeout = httpx.Timeout(cfg.timeout, connect=15.0)

    last_err: str = ""
    for attempt in range(2):
        got_any = False       # 是否已向客户端吐出过增量
        saw_done = False      # 是否收到 [DONE] 完整结束标记
        saw_reasoning = False  # 推理模型只吐了思考、没吐正文
        usage = None
        try:
            with httpx.Client(timeout=timeout) as client:
                with client.stream("POST", url, json=payload, headers=headers) as resp:
                    if resp.status_code in (408, 429, 499) or resp.status_code >= 500:
                        body = resp.read()[:300].decode("utf-8", "replace")
                        last_err = f"HTTP {resp.status_code}: {body}"
                        log.warning("LLM 流式瞬时失败(第%d次)：%s", attempt + 1, last_err)
                        continue
                    if resp.status_code != 200:
                        body = resp.read()[:400].decode("utf-8", "replace")
                        if resp.status_code == 403:
                            quota = _quota_error(body)
                            if quota:
                                raise quota
                        raise LLMError("LLM_API_ERROR",
                                       f"大模型接口返回 {resp.status_code}：{body[:300]}")
                    for line in resp.iter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            saw_done = True
                            break
                        try:
                            obj = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(obj.get("usage"), dict):
                            usage = obj["usage"]
                        for ch in obj.get("choices") or []:
                            d_obj = ch.get("delta") or {}
                            r_delta = d_obj.get("reasoning_content")
                            if isinstance(r_delta, str) and r_delta:
                                saw_reasoning = True  # 思考增量：不展示给客户，只做状态判断
                            delta = d_obj.get("content")
                            if isinstance(delta, str) and delta:
                                got_any = True
                                yield {"delta": delta}
            if not saw_done:
                if got_any:
                    raise LLMError("LLM_STREAM_INTERRUPTED",
                                   "网络中断，回复不完整，请重发一次")
                last_err = "流式连接提前结束"
                log.warning("LLM 流式提前结束(第%d次)", attempt + 1)
                continue
            if not got_any:
                last_err = ("模型思考占满输出预算，未返回正文" if saw_reasoning else "大模型返回了空内容")
                log.warning("LLM 流式空回复(第%d次, 仅思考=%s)", attempt + 1, saw_reasoning)
                continue
            # 计入 TOKEN 用量（与 llm_chat 同口径：首次触顶记一条使用记录）
            total = _record_tokens(user_id, usage)
            if (user_id and role != "admin" and limit > 0
                    and used < limit <= used + total):
                from ..usage import log_usage

                log_usage(user_id, "token_limit_hit",
                          {"tokens_used": used + total, "token_limit": limit})
            yield {"done": True, "usage": usage}
            return
        except LLMError:
            raise
        except httpx.TimeoutException:
            last_err = "请求超时" if not got_any else "流式读取超时"
            log.warning("LLM 流式超时(第%d次, got_any=%s)", attempt + 1, got_any)
            if got_any:
                raise LLMError("LLM_STREAM_INTERRUPTED", "网络中断，回复不完整，请重发一次")
        except httpx.HTTPError as e:
            last_err = f"网络错误：{e}"
            log.warning("LLM 流式网络错误(第%d次)：%s", attempt + 1, e)
            if got_any:
                raise LLMError("LLM_STREAM_INTERRUPTED", "网络中断，回复不完整，请重发一次")
        except (KeyError, IndexError, ValueError) as e:
            if got_any:
                raise LLMError("LLM_STREAM_INTERRUPTED", "网络中断，回复不完整，请重发一次")
            raise LLMError("LLM_BAD_RESPONSE", f"大模型返回格式异常：{e}")

    raise LLMError("LLM_UNAVAILABLE", f"大模型暂时不可用（{last_err}），请稍后重试")
