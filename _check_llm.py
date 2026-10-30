# -*- coding: utf-8 -*-
"""查 LLM 配置状态（不打印 Key 明文）：settings 是否已填 / branding 显示 / merge 后真实状态。"""
import json
import sys

sys.path.insert(0, "/opt/ai-excel-service")

import httpx

# 1. settings 表是否已填统一 API
import sqlite3  # noqa: E402

c = sqlite3.connect("/opt/ai-excel-service/data/app.db")
raw = c.execute("SELECT v FROM settings WHERE k='llm_global'").fetchone()
c.close()
if raw:
    try:
        d = json.loads(raw[0])
        filled = {k: bool(str(v).strip()) for k, v in d.items()}
        print("settings.llm_global 字段非空:", filled)
    except ValueError:
        print("settings.llm_global JSON 解析失败")
else:
    print("settings.llm_global: 未设置")

# 2. branding 实际返回
b = httpx.get("http://127.0.0.1:8001/api/branding", timeout=10).json()
print("branding.llm_configured =", b.get("llm_configured"), "| llm_mode =", b.get("llm_mode"))

# 3. 按 llm_client merge 口径算真实状态（与 resolve_user_llm 一致）
from app.services.llm_client import _merge_global_llm  # noqa: E402

print("merge 后真实 configured =", _merge_global_llm().configured)
