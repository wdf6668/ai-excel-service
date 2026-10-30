"""从 LLM 回复中提取 Python 代码块；无代码块时仅在整体可解析为 Python 时回退整段。"""
from __future__ import annotations

import ast
import re


def extract_python_code(text: str) -> str | None:
    if not text or not text.strip():
        return None

    # 优先 ```python / ```py 块（大小写不敏感），其次任意 ``` 块
    for pattern in (r"```(?:python|py)[ \t]*\n(.*?)```", r"```\s*\n(.*?)```"):
        m = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
        if m:
            code = m.group(1).strip()
            if code:
                return code

    # 回退1：代码块未闭合（回复被 max_tokens 截断，只认 ```python 开头的残段，
    # 不能把 ``` 之后的解释文字当代码）。能解析就用；不能解析也返回残段，
    # 让安全检查报「语法错误」并驱动带反馈的自动重试（好过误报「未返回代码」）。
    m = re.search(r"```(?:python|py)[ \t]*\n(.*)\Z", text, re.DOTALL | re.IGNORECASE)
    if m:
        tail = m.group(1).strip()
        if tail:
            return tail

    # 回退2：整段本身就是可解析的 Python（file 模式直接返回纯脚本）
    candidate = text.strip()
    try:
        ast.parse(candidate)
        return candidate
    except SyntaxError:
        return None
