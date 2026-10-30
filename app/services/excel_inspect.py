"""Excel 结构解析：sheet 名、表头、前 N 行摘要 + 列类型报告，供 LLM 生成代码用。

第十五轮起结构摘要与执行端读取同源（excel_reader.load_sheet）：
摘要里展示的表头/行数/前8行/列类型，就是生成代码用统一读取器读到的东西，
AI 看到什么就拿到什么，不会出现「摘要和数据对不上」。
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

from .excel_reader import load_sheet, meta_summary

MAX_CHARS = 6000   # 摘要总字符上限，超出截断
HEAD_ROWS = 8      # 每个 sheet 保留的前几行


def _head_cell(v):
    """前 8 行样本单元格 → JSON 安全值：NaN/NaT/pd.NA→空串，数值保留，其他转文本。

    float64 列的空值是 NaN 而非 None，若原样放进 inspect，上传响应的
    JSON 序列化（allow_nan=False）会直接 500（曾导致「各平台分润.xlsx」传不上去）。
    """
    if v is None:
        return ""
    try:
        if pd.isna(v):  # NaN / NaT / pd.NA
            return ""
    except (TypeError, ValueError):
        pass
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def _has_formula(path: str | Path) -> bool:
    """全表扫公式（data_only=False 读到的是公式文本），遇第一个即返回。
    有公式=说明该表存在「公式列值来自 Excel 缓存」的情况，需提示 LLM。"""
    try:
        wb = load_workbook(path, read_only=True, data_only=False)
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    for v in row:
                        if isinstance(v, str) and v.startswith("="):
                            return True
        finally:
            wb.close()
    except Exception:  # noqa: BLE001 - 公式检测失败不影响主流程
        return False
    return False


def inspect_workbook(path: str | Path, head_rows: int = HEAD_ROWS) -> dict:
    """读取工作簿结构。返回 {sheets:[{name,rows,cols,headers,head_rows,
    type_summary,has_formula}], truncated}。

    数据部分全部来自确定性读取器（合并已展开、类型已决策、表头已定位）。
    """
    path = str(path)
    has_formula = _has_formula(path)
    wb = load_workbook(path, read_only=True)
    sheetnames = list(wb.sheetnames)
    wb.close()

    sheets = []
    truncated = False
    for name in sheetnames:
        try:
            df, meta = load_sheet(path, name)
        except Exception:  # noqa: BLE001 - 单 sheet 读不开：如实报告，不让整个解析崩
            sheets.append({"name": name, "rows": 0, "cols": 0, "headers": [],
                           "head_rows": [], "type_summary": "",
                           "has_formula": has_formula, "error": "无法解析"})
            continue

        head = []
        for row in df.head(head_rows).itertuples(index=False, name=None):
            head.append([_head_cell(v) for v in row])

        sheets.append({
            "name": name,
            # 含表头口径：有表头 +1，无表头（首行即数据）不加，行数就是真实数据行数
            "rows": meta["rows"] + (1 if meta.get("header_row") else 0),
            "cols": meta["cols"],
            "headers": list(df.columns),
            "head_rows": head,
            # 原始前3行原文（含被判为表头/被排除的行）+ 歧义标记：AI 核对表头判定用
            "raw_head": [[_head_cell(v) for v in row] for row in meta.get("raw_head", [])],
            "header_row": meta.get("header_row", 0),
            "header_ambiguous": bool(meta.get("header_ambiguous")),
            "type_summary": meta_summary(meta),
            "has_formula": has_formula,
        })

    # 字符截断兜底：超大文件只保留靠前的 sheet 明细
    text = json.dumps(sheets, ensure_ascii=False, default=str)
    while len(text) > MAX_CHARS and sheets:
        sheets[-1]["head_rows"] = sheets[-1]["head_rows"][:3]
        text = json.dumps(sheets, ensure_ascii=False, default=str)
        if len(text) > MAX_CHARS and len(sheets) > 1:
            sheets.pop()
            truncated = True
        else:
            truncated = True
            break

    return {"sheets": sheets, "truncated": truncated}


def inspect_to_text(inspect: dict) -> str:
    """把结构摘要转成给 LLM 看的紧凑文本。"""
    lines = []
    for s in inspect.get("sheets", []):
        lines.append(f"Sheet「{s['name']}」: {s['rows']}行 x {s['cols']}列"
                     + ("，含公式（值为Excel保存的计算结果）" if s.get("has_formula") else ""))
        hr = s.get("header_row", 0)
        judge = (f"第{hr}行" if hr else "无表头（首行即数据）")
        if s.get("header_ambiguous"):
            judge += "，存疑(年份表头嫌疑)"
        lines.append(f"  表头判定: {judge} → 列名(清洗后): {s['headers']}")
        if s.get("raw_head"):
            for i, row in enumerate(s["raw_head"], 1):
                lines.append(f"  原始第{i}行: {row}")
        if s.get("type_summary"):
            lines.append("  " + s["type_summary"])
        if s.get("error"):
            lines.append(f"  ⚠ {s['error']}")
        for i, row in enumerate(s.get("head_rows", []), 1):
            lines.append(f"  第{i}行: {row}")
    if inspect.get("truncated"):
        lines.append("（内容过大，已截断，仅展示部分结构）")
    return "\n".join(lines)


def validate_xlsx(path: str | Path) -> str | None:
    """试开文件校验，返回错误信息或 None（有效）。"""
    try:
        wb = load_workbook(path, read_only=True)
        wb.close()
        return None
    except Exception as e:  # noqa: BLE001 - 任何打开失败都视为无效文件
        return f"文件不是有效的 Excel：{e}"
