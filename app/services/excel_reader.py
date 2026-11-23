"""确定性 Excel 读取层（第十五轮）。

为什么存在：pandas.read_excel 自动猜类型 → 手机号/编号变科学计数、前导零丢失、
合并单元格读成 NaN、空值口径混乱、日期误判。这里改为 openpyxl 逐格读原始值，
按单元格真实类型手动决策每一列 dtype，绝不让 pandas 猜。

同源共用：服务端结构摘要（excel_inspect）与子进程生成代码
（from app.services.excel_reader import read_excel）用的是同一实现，
保证「同一文件每次读出来一致、读出来就是客户表里的原样」。

注意：本模块会被生成代码在子进程里 import（runner 白名单含 app、
PYTHONPATH=项目根），只能依赖 pandas/openpyxl/标准库，不要 import app 其它模块。
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

_FULLWIDTH_NUM = re.compile(r"[０-９]")                # 全角数字
_THOUSANDS = re.compile(r"^-?\d{1,3}(,\d{3})+(\.\d+)?$")  # 千分位文本
_INT64_MAX = 2 ** 63 - 1
_HEADER_SCAN_ROWS = 15   # 表头扫描范围：找第一个「非空单元格 ≥2」的行
_DATE_HINTS = re.compile(r"日期|时间|date|time|年月日", re.I)  # 列名含这些才自动识别日期


def _norm_date_text(v) -> str:
    """日期文本归一：2026年11月18日 → 2026-11-18，压缩多余空白。"""
    s = _norm_str(v).replace("年", "-").replace("月", "-").replace("日", "")
    return re.sub(r"\s+", " ", s).strip()


def _try_text_dates(values: list, nonempty: list, name: str):
    """文本日期列强健解析 → datetime 列表；不是「整列都是日期」则返回 None。

    为什么只在列名含日期语义时启用：防止把员工编号/单号这类「20261118」的纯数字
    文本误转成日期（数据错比算不出更严重）。要求全列 100% 可解析——坏一行就整体
    不转、保持文本原样，绝不改写认不出的值。
    支持：2026-11-18 / 2026-11-18 08:00 / 2026/11/18 / 2026.11.18 / 2026年11月18日 /
    2026-11-18T08:00:00 / 20261118 / 2026-11 等混合格式。
    """
    if not name or not _DATE_HINTS.search(str(name)):
        return None
    texts = pd.Series([_norm_date_text(v) for v in nonempty], dtype="object")
    try:
        dts = pd.to_datetime(texts, errors="coerce", format="mixed")
    except Exception:  # noqa: BLE001 老版本 pandas 不认 mixed → 交给逐值兜底
        dts = pd.Series([pd.NaT] * len(texts), dtype="datetime64[ns]")
    if dts.isna().any():
        fixed = dts.copy()
        for i, s in enumerate(texts.tolist()):
            if not pd.isna(fixed.iloc[i]):
                continue
            one = pd.NaT
            if re.fullmatch(r"\d{8}", s):
                one = pd.to_datetime(s, format="%Y%m%d", errors="coerce")
            elif re.fullmatch(r"\d{6}", s):
                one = pd.to_datetime(s, format="%Y%m", errors="coerce")
            elif re.fullmatch(r"\d{4}[./-]\d{1,2}[./-]\d{1,2}", s):
                one = pd.to_datetime(s.replace(".", "-").replace("/", "-"),
                                     format="%Y-%m-%d", errors="coerce")
            elif re.fullmatch(r"\d{4}[./-]\d{1,2}", s):
                one = pd.to_datetime(s.replace(".", "-").replace("/", "-"),
                                     format="%Y-%m", errors="coerce")
            if not pd.isna(one):
                fixed.iloc[i] = one
        dts = fixed
    if dts.isna().any():
        return None  # 有认不出的值 → 整体不转，保持文本原样（安全优先）
    it = iter(dts.tolist())
    return [None if _is_blank(v) else next(it) for v in values]


def _norm_str(v) -> str:
    """文本归一：nbsp→普通空格 + 去首尾空白（全角数字保留原样，属数据不擅改）。"""
    return str(v).replace("\u00a0", " ").strip()


def _is_blank(v) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return _norm_str(v) == ""
    return False


def _num_to_str(v) -> str:
    """数字转保真文本：整数值不带 .0（123.0→'123'），其余按原字面。"""
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:  # NaN 不应出现在原始单元格，兜底
            return ""
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v)


def _decide_column(values: list, name: str = "") -> tuple[str, list, list[str]]:
    """按一列的非空原始值决策 dtype。返回 (kind, 转换后的列值, 告警)。

    kind ∈ int64 / Int64 / float64 / datetime64 / boolean / str
    空单元格：数值列→pd.NA/NaN，日期列→NaT，文本列→None（写 Excel 即空白）。
    混型列一律 str 保真——宁可让 AI 显式 to_numeric，也不静默转换改变原值。
    """
    warnings: list[str] = []
    nonempty = [v for v in values if not _is_blank(v)]
    has_blank = len(nonempty) != len(values)

    if not nonempty:
        return "str", list(values), ["空列（无数据）"]

    def all_of(pred) -> bool:
        return all(pred(v) for v in nonempty)

    is_bool = all_of(lambda v: isinstance(v, bool))
    is_int = all_of(lambda v: (not isinstance(v, bool)) and isinstance(v, int))
    is_num = all_of(lambda v: isinstance(v, (int, float)) and not isinstance(v, bool))
    is_dt = all_of(lambda v: isinstance(v, (datetime, date)))
    is_str = all_of(lambda v: isinstance(v, str))

    # 1) 纯布尔 → 可空 boolean
    if is_bool:
        return "boolean", values, warnings

    # 2) 纯整数（含"整值浮点"如 Excel 里的 123.0）→ 整数语义，绝不落成 1.38E+10
    if is_int or (is_num and all(float(v).is_integer() for v in nonempty)):
        ints = [int(v) for v in nonempty]
        if max(abs(x) for x in ints) > _INT64_MAX:
            warnings.append("超大整数已按文本保真（避免精度丢失）")
            return "str", [None if _is_blank(v) else _num_to_str(v) for v in values], warnings
        if has_blank:
            return "Int64", [None if _is_blank(v) else int(v) for v in values], warnings
        return "int64", [int(v) for v in values], warnings

    # 3) 数字（含小数）→ float64；空即 NaN
    if is_num:
        return "float64", [None if _is_blank(v) else float(v) for v in values], warnings

    # 4) 日期时间 → datetime64，空即 NaT
    if is_dt:
        out = []
        for v in values:
            if _is_blank(v):
                out.append(None)
            elif isinstance(v, datetime):
                out.append(v)
            else:  # date → 当天零点
                out.append(datetime(v.year, v.month, v.day))
        return "datetime64", out, warnings

    # 5) 纯文本 → 列名含日期语义且整列可解析时，统一转 datetime64（模型不必再猜格式）
    if is_str:
        dt_vals = _try_text_dates(values, nonempty, name)
        if dt_vals is not None:
            warnings.append("日期列已自动识别为标准日期（带/不带时分秒、- / . 年月日等混合格式均可，"
                            "可直接按年/月/日统计）")
            return "datetime64", dt_vals, warnings
        out = [None if _is_blank(v) else _norm_str(v) for v in values]
        sample = [v for v in out if v]
        if any(_FULLWIDTH_NUM.search(str(v)) for v in sample):
            warnings.append("含全角数字（计算前需转半角）")
        if any(_THOUSANDS.match(str(v)) for v in sample):
            warnings.append("含千分位数字文本（计算前需去逗号）")
        return "str", out, warnings

    # 6) 混型（数字+文本、日期+文本、bool+数字……）→ str 保真，不替客户改数据
    warnings.append("混型列已按文本保真（计算前请 to_numeric/to_datetime 显式转换，非法行需报告不得静默丢弃）")
    out = []
    for v in values:
        if _is_blank(v):
            out.append(None)
        elif isinstance(v, str):
            out.append(_norm_str(v))
        elif isinstance(v, (datetime, date)):
            out.append(v.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            out.append(_num_to_str(v))
    if any(_FULLWIDTH_NUM.search(str(v)) for v in out if v):
        warnings.append("含全角数字（计算前需转半角）")
    return "str", out, warnings


def _locate_header(grid: list[list]) -> int:
    """表头行 = 第一个「非空单元格数 ≥2」的行（跳过顶部标题/说明/空行）。"""
    for i, row in enumerate(grid[:_HEADER_SCAN_ROWS]):
        if sum(1 for v in row if not _is_blank(v)) >= 2:
            return i
    return 0


def _classify_candidate(row: list) -> str:
    """候选表头行分类：'header' / 'data' / 'ambiguous'。

    表头几乎总是文字标签；数据行常带数值。三档：
    - 有小数、日期、布尔、非年份整数 → 'data'（明确是数据，绝不当表头吃掉）；
    - 全文字（或空） → 'header'；
    - 只有「年份整数(1900-2100) + 文字」混排 → 'ambiguous'（年份表头常见，
      如 [项目, 2024, 2025]，也可能是真数据）。歧义时调用方按「宁可当数据」
      处理（行不许丢），并在告警里要求 AI 核对原始前几行、可用 header_row= 纠正。
    """
    has_strong = has_year = False
    for v in row:
        if _is_blank(v):
            continue
        if isinstance(v, bool):
            has_strong = True
        elif isinstance(v, (datetime, date)):
            has_strong = True
        elif isinstance(v, int):
            if 1900 <= v <= 2100:
                has_year = True
            else:
                has_strong = True
        elif isinstance(v, float):
            # 整值浮点按整数口径（Excel 有时把 2024 存成 2024.0）
            if v.is_integer() and 1900 <= int(v) <= 2100:
                has_year = True
            else:
                has_strong = True
    if has_strong:
        return "data"
    if has_year:
        return "ambiguous"   # 年份±文字，无强数据信号
    return "header"   # 纯文字表头（候选行本就保证 ≥2 个非空）


def _expand_merges(ws, grid: list[list]) -> int:
    """合并单元格展开：区域内全部填左上角的值（客户表最常见的 NaN 大坑）。
    表头行内的合并同样展开（重复列名在列名清洗时加 _2 后缀）。返回展开个数。"""
    n = 0
    for rng in ws.merged_cells.ranges:
        val = ws.cell(row=rng.min_row, column=rng.min_col).value
        if _is_blank(val):
            continue
        n += 1
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                gi, gj = r - 1, c - 1
                if 0 <= gi < len(grid) and 0 <= gj < len(grid[gi]):
                    grid[gi][gj] = val
    return n


def _hidden_dims(ws) -> tuple[int, list[int]]:
    """被隐藏的行数/列序号（隐藏≠删除，数据照读，仅告警提示 AI）。"""
    hidden_rows = [i for i, d in ws.row_dimensions.items() if d.hidden]
    hidden_cols = [j for j, d in ws.column_dimensions.items() if d.hidden]
    return len(hidden_rows), hidden_cols


def load_sheet(path, sheet=None, header_row=None) -> tuple[pd.DataFrame, dict]:
    """确定性读取一个 sheet → (DataFrame, 元数据报告)。

    步骤：data_only 读缓存公式值 → 表头定位 → 合并展开 → 尾部空行截断 →
    逐列按原始类型定 dtype → 构造 DataFrame。meta 供结构摘要与 AI 告警用。

    header_row：显式指定表头位置（1-based，0=无表头整表是数据），None=自动判定。
    自动判定只做「宁可当数据」的安全偏置（行绝不丢），判定可能错——meta 里带
    原始前3行(raw_head)，AI 核对后可用 header_row= 显式纠正两个方向的误判。
    """
    path = str(path)
    wb = load_workbook(path, data_only=True, read_only=False)  # 普通模式才有 merged_cells
    try:
        if sheet is None or sheet not in wb.sheetnames:
            sheet = wb.sheetnames[0]
        ws = wb[sheet]

        max_r, max_c = ws.max_row or 1, ws.max_column or 1
        grid = [[ws.cell(row=r, column=c).value for c in range(1, max_c + 1)]
                for r in range(1, max_r + 1)]

        merged_n = _expand_merges(ws, grid)

        # 横向合并的大标题行（0-based 行号）：如首行「支付订单」横跨 20 列的合并横幅，
        # 展开后整行同值，会被误当表头（真字段名在下一行）→ 双层表头选错列的根因
        wide_rows = {rng.min_row - 1 for rng in ws.merged_cells.ranges
                     if rng.min_row == rng.max_row and rng.max_col - rng.min_col >= 1}

        # 尾部全空行截断（格式化虚高行不进数据；中间空白行保留，行数与客户表一致）
        last = 0
        for i, row in enumerate(grid):
            if any(not _is_blank(v) for v in row):
                last = i + 1
        grid = grid[:last]

        if not grid:
            return pd.DataFrame(), {"sheet": sheet, "rows": 0, "cols": 0,
                                    "columns": [], "warnings": ["sheet 无数据"]}

        h = _locate_header(grid)
        # 双层表头：候选行是「横向合并横幅 + 展开后整行同值」，且下一行是全文字
        # 字段名行 → 真表头在下一行，横幅随表头一起排除（它不是数据行）。
        # 显式 header_row 不走此分支；下一行不是字段名行则保持原判定（不冒险）。
        if header_row is None:
            while (h in wide_rows and h + 1 < len(grid)
                   and len({_norm_str(v) for v in grid[h] if not _is_blank(v)}) == 1
                   and _classify_candidate(grid[h + 1]) == "header"):
                h += 1
        # 表头判定：显式 header_row 优先；自动判定按候选行分类，
        # data/ambiguous 一律「宁可当数据」（行绝不丢），由 AI 核对原始前几行后纠正
        ambiguous = False
        if header_row is None:
            cand = _classify_candidate(grid[h])
            ambiguous = cand == "ambiguous"
            no_header = cand != "header"
            data_start = h if no_header else h + 1
            raw_header = None if no_header else grid[h]
        else:
            hr = int(header_row)
            if hr <= 0:                      # 显式无表头：整表是数据
                no_header, data_start, raw_header = True, 0, None
            else:                            # 显式表头在第 hr 行（1-based）
                hr = min(hr, len(grid))
                no_header, data_start, raw_header = False, hr, grid[hr - 1]
        rows = grid[data_start:]
        # 数据区内逐行统计（同时得出中间空白行数）：这是全表结构体检的原料。
        # eff_width=有效列宽（最后一个非空位置+1）：可空列多的表用「非空个数」比对
        # 会把正常行误报成参差，用有效宽度只看数据实际延伸到第几列，降噪音
        nonempty_cnt: list[int] = []
        eff_width: list[int] = []
        blank_mid = 0
        for row in rows:
            idxs = [i for i, v in enumerate(row) if not _is_blank(v)]
            nonempty_cnt.append(len(idxs))
            eff_width.append(idxs[-1] + 1 if idxs else 0)
            if not idxs:
                blank_mid += 1

        # 全表结构体检：结构摘要只给 AI 看前几行样例，「后面行跟前面对不齐」这类
        # 异常样例里看不到——由脚本扫完全部数据行，把异常行号（原表 1-based）写进告警。
        def _orig(i: int) -> int:
            return data_start + i + 1

        width_hist = Counter(c for c in eff_width if c > 0)
        ragged_note = seg_note = repeat_note = ""
        if width_hist:
            mode_w = width_hist.most_common(1)[0][0]
            over = [i for i, w in enumerate(eff_width) if w > mode_w]          # 超出常态=疑似错位串列
            short = [i for i, w in enumerate(eff_width) if 0 < w < mode_w]     # 尾部缺格
            # 优先报「超出」；「短于」只在少数派（≤20%）时报——可空列多的表
            # 尾部缺格是常态，全表过半都短说明不是异常，报了只会淹没真问题
            diff_idx = over or (short if len(short) <= max(3, len(rows) // 5) else [])
            if diff_idx:
                eg = "、".join(str(_orig(i)) for i in diff_idx[:3])
                ragged_note = (f"有效列宽不齐：多数行数据止于第 {mode_w} 列，{len(diff_idx)} 行不同"
                               f"（如第 {eg} 行）——可能错位/缺格/被合并，按每行实际"
                               "非空位置理解，禁止假设每行都是满列")
            seg_idx = [i for i, c in enumerate(nonempty_cnt) if c == 1 and mode_w >= 3]
            if seg_idx:
                eg = "、".join(str(_orig(i)) for i in seg_idx[:3])
                seg_note = (f"疑似分段小标题行：第 {eg} 行整行只有 1 个非空值——"
                            "表可能由多段拼接，这些行是段标题不是数据，按段分组处理")
            if raw_header is not None:
                hdr = [("" if _is_blank(v) else _norm_str(v)) for v in raw_header]
                hdr_ne = sum(1 for x in hdr if x)
                rep_idx: list[int] = []
                if hdr_ne:  # 只比对非空数与表头相同的行（候选极少，全表比对不费时）
                    for i, row in enumerate(rows):
                        if nonempty_cnt[i] != hdr_ne:
                            continue
                        cur = [("" if _is_blank(v) else _norm_str(v)) for v in row[:len(hdr)]]
                        cur += [""] * (len(hdr) - len(cur))
                        if cur == hdr:
                            rep_idx.append(i)
                if rep_idx:
                    eg = "、".join(str(_orig(i)) for i in rep_idx[:3])
                    repeat_note = (f"重复表头行：第 {eg} 行与表头完全相同（分段重复表头）"
                                   "——按段处理，这些行不计入数据")

        # 列名清洗：有表头→空→列N、重复→_2/_3、trim nbsp；无表头→列1..列N
        names: list[str] = []
        if raw_header is None:
            width = max((len(r) for r in rows), default=0)
            names = [f"列{j + 1}" for j in range(width)]
        else:
            seen: dict[str, int] = {}
            for j, v in enumerate(raw_header):
                base = _norm_str(v) if not _is_blank(v) else f"列{j + 1}"
                if base in seen:
                    seen[base] += 1
                    base = f"{base}_{seen[base]}"
                else:
                    seen[base] = 1
                names.append(base)

        # 丢弃尾部空行内的全空行保留策略：中间空行保留，仅列报告
        columns_meta, col_values = [], {}
        for j, name in enumerate(names):
            raw_col = [row[j] if j < len(row) else None for row in rows]
            kind, vals, warns = _decide_column(raw_col, name)
            col_values[name] = vals
            columns_meta.append({"name": name, "dtype": kind, "warnings": warns})

        df = pd.DataFrame(col_values)

        # dtype 落地（pd.array 保证 Int64/boolean 是 pandas 扩展类型，写出不带 .0）
        for j, cm in enumerate(columns_meta):
            name = cm["name"]
            k = cm["dtype"]
            if k == "int64":
                df[name] = pd.array(df[name].tolist(), dtype="int64")
            elif k == "Int64":
                df[name] = pd.array(df[name].tolist(), dtype="Int64")
            elif k == "boolean":
                df[name] = pd.array(df[name].tolist(), dtype="boolean")
            elif k == "float64":
                df[name] = pd.array(
                    [pd.NA if (v is None) else v for v in df[name].tolist()],
                    dtype="float64")
            elif k == "datetime64":
                df[name] = pd.to_datetime(
                    pd.Series(df[name].tolist()), errors="coerce")

        hidden_rows, hidden_cols = _hidden_dims(ws)
        if hidden_rows:
            ws_note = f"存在 {hidden_rows} 个隐藏行（未删除，已计入数据）"
        else:
            ws_note = ""
        if hidden_cols:
            wc_note = f"存在 {len(hidden_cols)} 列被隐藏（未删除，已计入数据）"
        else:
            wc_note = ""

        warnings = []
        if no_header and ambiguous:
            warnings.append("表头判定存疑：首行是「文字+数字(年份)」混合，既可能是年份表头"
                            "也可能是数据。已按无表头读（首行保留为数据、列名为 列1..列N）。"
                            "请核对『原始前几行』：若首行其实是表头，用 "
                            "read_excel(path, sheet=表名, header_row=1) 重读纠正")
        elif no_header:
            warnings.append("该表没有表头（首行即数据）：列名已按列1..列N生成，"
                            "第一行数据已计入；请按位置并结合前几行样例理解列含义，"
                            "禁止把任何数据行当表头丢弃。若核对『原始前几行』后发现"
                            "首行其实是表头，可用 read_excel(path, sheet=表名, header_row=1) 纠正")
        else:
            warnings.append(f"表头判定为第 {data_start} 行（该行已从数据中排除）。"
                            "请核对『原始前几行』确认它确实是列名标签：若它其实是数据行，"
                            "必须改用 read_excel(path, sheet=表名, header_row=0) 整表按数据读"
                            "（数据行一行都不许丢）；若表头不在这一行，用 header_row=N 指定实际行号")
        if merged_n:
            warnings.append(f"已展开 {merged_n} 个合并单元格（区域填左上值）")
        if blank_mid:
            warnings.append(f"中间空白行 {blank_mid} 行（已保留，行数与表一致）")
        for _note in (ragged_note, seg_note, repeat_note):  # 全表结构体检（扫过所有行）
            if _note:
                warnings.append(_note)
        if ws_note:
            warnings.append(ws_note)
        if wc_note:
            warnings.append(wc_note)

        meta = {
            "sheet": sheet,
            "header_row": data_start if not no_header else 0,  # 1-based；0=无表头（首行即数据）
            "header_ambiguous": ambiguous,       # 年份表头嫌疑（自动判定，AI 需核对）
            "raw_head": grid[:3],                # 原始前3行原文（含被判为表头的那行）
            "rows": len(df),
            "cols": len(df.columns),
            "columns": columns_meta,
            "merged_expanded": merged_n,
            "blank_rows": blank_mid,
            "hidden_rows": hidden_rows,
            "hidden_cols": len(hidden_cols),
            "warnings": warnings,
        }
        return df, meta
    finally:
        wb.close()


def read_excel(path, sheet=None, header_row=None) -> pd.DataFrame:
    """生成代码统一读取入口（薄封装）：返回类型已定好的干净 DataFrame。

    用法：df = read_excel(FILE_1_PATH)            # 默认第一个 sheet，表头自动判定
          df = read_excel(FILE_1_PATH, sheet="Sheet2")
          df = read_excel(FILE_1_PATH, header_row=0)   # 无表头（整表都是数据）
          df = read_excel(FILE_1_PATH, header_row=3)   # 表头在第 3 行
    自动判定可能错：请拿结构摘要里的『原始前几行』核对，不符就传 header_row= 纠正。
    meta（列类型/告警）见 load_sheet；结构摘要里已同步告知各列类型。
    """
    return load_sheet(path, sheet, header_row)[0]


def meta_summary(meta: dict) -> str:
    """把 meta 压成结构摘要里的两行文本：[列类型] 与 [数据告警]。"""
    if not meta.get("columns"):
        return ""
    parts = []
    for i, cm in enumerate(meta["columns"], 1):
        item = f"{i}.{cm['name']}({cm['dtype']})"
        if cm["warnings"]:
            item += "[" + "；".join(cm["warnings"]) + "]"
        parts.append(item)
    lines = ["[列类型] " + "  ".join(parts)]
    if meta.get("warnings"):
        lines.append("[数据告警] " + "；".join(meta["warnings"]))
    return "\n".join(lines)
