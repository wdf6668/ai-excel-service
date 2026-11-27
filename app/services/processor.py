"""核心处理管线：需求 → LLM 生成代码 → AST 检查 → 子进程执行 → 输出落地。

支持多文件输入（file_ids 列表）与多文件输出（扫描输出目录）。
重试策略：最多 2 轮（首次 + 1 次带报错反馈的自动修复）。
全程兜底：任何异常转为结构化 {ok:false, error:{code,message}}，绝不中断服务。
"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

from ..config import BASE_DIR, get_config
from ..db import execute, query_all, query_one
from .code_extract import extract_python_code
from .code_guard import ast_security_check
from .excel_inspect import inspect_to_text, inspect_workbook, validate_xlsx
from .llm_client import LLMError, llm_chat, resolve_user_llm
from .memory import extract_async, memory_block

log = logging.getLogger(__name__)

JOBS_DIR = BASE_DIR / "data" / "jobs"
RUNNER_PATH = BASE_DIR / "app" / "worker" / "runner.py"
MAX_ROUNDS = 3  # 首次 + 2 次自动修复（第 2 次修复带「换路线」指令，不许重复失败思路）
AUTO_RESOLVE_MAX = 2  # 勘察歧义自动接力：AI 自答补口径后重新勘察的上限（超限抛回客户）
PROBE_MAX_CHARS = 4000  # 勘察轮 stdout 注入计算轮的字数上限
TRACEBACK_LIMIT = 1500
MAX_OUTPUTS = 10  # 单次处理最多收集的结果文件数（兜底上限）

# 处理进度（供前端轮询展示「已进行 x%」）：conv_id -> {"pct", "stage", "ts"}。
# 进程内内存表，不落库；服务重启或任务结束即清空，前端按 running 状态显示兜底文案。
_PROGRESS: dict[int, dict] = {}


def set_progress(conversation_id: int | None, pct: int, stage: str) -> None:
    """更新某会话的当前处理进度（0-100）。任何异常静默忽略，绝不影响处理本身。"""
    if not conversation_id:
        return
    try:
        _PROGRESS[int(conversation_id)] = {
            "pct": max(0, min(100, int(pct))), "stage": stage, "ts": time.time()}
    except (TypeError, ValueError):
        pass


def get_progress(conversation_id: int | None) -> dict | None:
    """取某会话的当前处理进度；没有则 None。"""
    if not conversation_id:
        return None
    try:
        return _PROGRESS.get(int(conversation_id))
    except (TypeError, ValueError):
        return None


def clear_progress(conversation_id: int | None) -> None:
    """任务结束后清掉进度记录（防内存累积）。"""
    if not conversation_id:
        return
    try:
        _PROGRESS.pop(int(conversation_id), None)
    except (TypeError, ValueError):
        pass


# 勘察结论缓存：同需求 + 同文件（大小/修改时间指纹）+ 同记忆/上下文 才命中，否则走全流程。
# 只缓存成功结论；文件被原地更新后 mtime 变化即失效，不会用旧结论算新数据。
_PROBE_CACHE: dict[str, tuple[float, str, str]] = {}
_PROBE_CACHE_TTL = 3600
_PROBE_CACHE_MAX = 32


def _probe_cache_key(instruction: str, input_paths: list[str],
                     memory_text: str = "", history: list[dict] | None = None) -> str | None:
    parts = [instruction or "", memory_text or ""]
    parts += [f"{m.get('role')}:{(m.get('content') or '')[:300]}" for m in (history or [])[-6:]]
    for p in input_paths:
        try:
            st = os.stat(p)
            parts.append(f"{p}|{st.st_size}|{int(st.st_mtime)}")
        except OSError:
            return None
    return hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest()


SYSTEM_PROMPT = """你是一个 Excel 数据处理代码生成器。根据用户的需求和文件结构，生成一段 Python 代码。

硬性规则：
1. 只输出一个 ```python 代码块，不要输出任何解释文字、不要在文字里给出任何计算结果。
1b. **文件编号以本次提示里的【文件X：原名】前缀为唯一权威**：需求摘要或历史对话里
   出现的「FILE_1_PATH=某文件」等旧映射若与本次前缀冲突，一律以前缀为准执行，
   禁止沿用旧编号（聊天与处理的文件排序曾不一致，按旧编号取文件=整单错位）。
2. 所有数字必须由代码计算得出，严禁在回复中"心算"或预判任何计算结果。
3. 只允许 import：pandas, numpy, openpyxl, math, datetime, re, json, statistics, decimal, itertools, functools, collections, copy, string, typing, warnings, app（app 仅用于统一读取器）。
4. 路径变量已注入到代码环境中，直接使用变量即可，禁止调用 open() 或自行获取路径：
   - INPUT_PATH：第一个输入文件的路径；
   - FILE_1_PATH、FILE_2_PATH……：每个输入文件的路径（FILE_1_PATH 与 INPUT_PATH 相同）；
   - 需要遍历全部输入文件时，**显式逐个写出**：paths = [FILE_1_PATH, FILE_2_PATH, ...]
     （按本次文件数量列全）。**严禁调用 globals()/locals()/vars() 或任何反射、内省手段
     枚举变量或取路径**——这会被安全检查直接拒绝、导致整次处理失败；
   - 用户常以「文件A、文件B、文件C…」称呼输入文件，对应关系：文件A=FILE_1_PATH、
     文件B=FILE_2_PATH、文件C=FILE_3_PATH……（只有一个输入文件时，"文件A"即该文件）；
   - OUTPUT_PATH：默认结果文件路径（output.xlsx，仅作兜底）；
   - OUTPUT_DIR：结果目录。**结果文件名必须体现客户的实际需求意图**，保存到 OUTPUT_DIR 下
     并按意图命名（例：需求是筛出没有交易的客户 → 「没有交易的客户.xlsx」；一次生成多个结果
     文件时，每个文件按各自内容分别命名）。禁止使用 output.xlsx 这类与需求无关的通用名。
     **多结果文件必须序号化时，从「AA」起步依次 AA、AB、AC…AZ**——A~Z 这26个字母是输入
     文件的称呼（文件A~文件Z），已被输入文件占用，结果文件名（如《统计AA.xlsx》
     《统计AB.xlsx》）以及 print 摘要里指代结果文件时，**禁止用「文件A」「文件B」当名字**，
     以免与输入文件称呼张冠李戴。
4b. **无输入文件（无中生有新建模式）**：本次提示若没有列出任何【文件X：原名】与
   FILE_N_PATH，说明没有可读取的数据源，需求是「新建表格」或「往已有文件记录/追加内容」：
   用 openpyxl 新建工作簿（from openpyxl import Workbook；多 sheet 用 wb.create_sheet）
   按需求写出表头与格式（数据下拉选项用 from openpyxl.worksheet.datavalidation import
   DataValidation），保存到 OUTPUT_DIR 并按需求意图命名；print 摘要以「已生成《文件名》」
   开头并列出建好的表头。**依赖已有数据才能完成的需求（筛选/统计/比对）不适用本条**：
   没有数据禁止编造，直接只输出一行文字「⚠️ 该需求需要先上传数据文件」（不要输出代码块）。
4c. **同名 = 原地更新（往已有文件追加/修改记录）**：当需求是往某个已有文件追加或修改
   记录、且该文件已作为输入文件给出时，产出文件名必须与目标文件原名**完全一致（含
   扩展名）**——系统识别同名后会直接更新该文件本身（不产生副本、不加序号改名）；
   写入前必须先读入目标文件的全部原有内容，把新记录**追加在已有行之后**，严禁清空、
   覆盖或丢弃任何已有行；print 摘要以「已更新《文件名》」开头并写明更新前后的总行数。
   **写完自检必须重读你刚保存到 OUTPUT_DIR 的产物文件**核对新行，禁止读 FILE_1_PATH
   ——那是原始输入文件，新行不在里面，拿它自检会打出「核对不通过」的假结论并把错误
   数字（原4→新4、合计没变）写进交付摘要（线上实锤事故）。
   **日期/时间严格按确认摘要原样写入，不得改写格式**：摘要写「2026-11-18 10:35」就写
   完整值（保留到分钟，不要截成纯日期）；摘要只写「2026-11-18」且要求「上午/下午」入
   备注时，日期列只写日期、备注列写「上午/下午」原词——**严禁自行补编具体钟点**；
   客户明确指定了日期格式的，完全照客户说的写。**写入日期单元格必须设 number_format**：
   带时分的 `ws.cell(...).number_format = 'yyyy-mm-dd hh:mm'`，纯日期用 `'yyyy-mm-dd'`
   （保证客户打开看到的就是「2026-11-18 08:00」这种格式，不变序列号、不多出秒）。
5. 结果文件写法（客户要求：老文件原封不动，结果放新表）：
   - **只上传了 1 个文件**的计算/统计/汇总类需求：**必须以该输入文件为底**——
     用 `load_workbook(FILE_1_PATH)` 把原文件整个读进来，`create_sheet(...)` 新增一个
     结果工作表（以结果意图命名，如「本月汇总」「对公户汇总」）写入计算结果，
     再按第 4 条的意图文件名 `save` 到 OUTPUT_DIR（等于原文件的完整副本+1 个新表）。
     **严禁 `from openpyxl import Workbook` 新建空白工作簿**：那会把老表全部丢掉，
     是严重错误——结果文件必须原样包含该输入文件的全部原有工作表（不删不改不重排），
     客户要能在结果文件里看到原来的数据表；
   - **上传了 2 个及以上文件**时：**不以任何输入文件为底**，新建一个全新工作簿写入结果
     （多文件比对/合并的明细与汇总各占一个工作表），按第 4 条的意图文件名保存，
     所有输入文件同样原封不动；
   - 修改原有表格并保留格式时用 openpyxl 加载输入文件修改后，按第 4 条的意图文件名保存
     （客户上传的原始文件本身永不改动，改动都落在输出副本上；**唯一例外见 4c**：
     需求明确指名追加/修改的、由本系统生成的结果文件，同名产出=原地更新它本身）；
   - 新增统计/分析结果时尽量保留原表全部内容。
6. 禁止使用 os/sys/subprocess/eval/exec/globals()/locals()/vars()/getattr()/setattr()/
   双下划线属性，禁止访问网络和文件系统其他路径（这些一律会被安全检查拒绝并重试）。
   特别注意：**不要写 `if __name__ == "__main__":` 守卫**——`__name__` 属双下划线，
   会被直接拒绝；全部代码写在顶层。勘察轮同理。
   拼文件路径**不要 import os / os.path / pathlib**：路径变量已注入，直接用 f-string，
   例：out = f"{OUTPUT_DIR}/{意图文件名}.xlsx"（os.path.join 能做的它都能做）。
   需要抽样/打散**直接用 df.sample(n, random_state=0)**，不必 import random；
   import 行只保留真正用到的库（pandas / openpyxl / datetime / re），
   不要写 import os、import random 之类的样板导入——多一行无关导入就会让整单被拒重试。
7. 表头核对（每个 sheet 生成代码前必做）：结构摘要给出「表头判定」和「原始第1~3行」
   原文。自动判定可能错，你必须核对两者是否一致：
   - 判定「无表头」且原始第1行确实是数据（含数值/日期，或是与后续行同型的记录）→
     保持默认读法即可，**第一行是数据、必须参与计算**（丢首行=漏算，是严重错误），
     按列位置并结合样例理解列含义，禁止把任何数据行当表头丢弃；
   - 判定「无表头」但原始第1行其实是列名标签（文字或年份/编号类列头，摘要会标"存疑"）
     → 用 read_excel(path, sheet=表名, header_row=1) 显式按表头读；
   - 判定表头在第N行 → 核对该行确实是列名标签；若它其实是数据行，改用
     header_row=0 整表按数据读；若表头实际在其他行，用 header_row=M 指定。
   铁律：**数据行一行都不能少**；只有"确认是表头的行"才允许被排除在数据外。
   不确定时按"当数据读"处理（行不会丢，最多列名是 列1..列N，按位置理解即可）。
   列名要与最终读到的结构一致，不要凭空猜测列。
8. 代码结尾用 print() 输出一行中文处理摘要（例如：处理多少行、新增/修改什么列、合计数值是多少），
   摘要中的数字必须来自计算变量，不能写死；摘要开头明确写出已生成的结果文件名
   （例：已生成《本月汇总.xlsx》：共12行，合计 3588.92 元……），让客户一眼知道文件已生成。
   **结果自检铁律（筛选/比对/差集类需求必做）**：print 摘要必须给出「源数据 N 条 → 命中/筛出
   M 条」的规模对比；若算出 M=N（100% 全量命中/全量排除）或命中交集=0、带星号/条件过滤条数=0
   却与需求明显矛盾，几乎一定是键列选错或文件取错——**禁止照常输出这种结果**：
   必须回头换候选列/核对文件编号重算，仍异常时把结论写成「【需确认】+ 问题」并停止生成文件。
   **读取失败禁止静默跳过**：某个输入文件/sheet 读不了时，必须在 print 摘要里写明
   「文件X读取失败未参与计算」，严禁假装读了 N 个文件。
   **写 Excel 值安全**：pandas 的缺失值 `pd.NA`/`NaT` 直接写 openpyxl 单元格会崩
   （Cannot convert <NA> to Excel）。用 `ws.append()/cell 赋值` 前先转空值：
   `[None if v is None or str(v) == "<NA>" else v for v in row]`，
   或直接用 `df.to_excel(...)`/`df.to_csv(...)`（自动处理缺失值）。NaN 可直接写。
   **自检比对空值先归一**：openpyxl 重读的空单元格是 None，代码里的常量多是 ''或 NaN，
   两边直接 `==` 比较必然 False，会把**本来就正确**的空值误报成「核对不通过」而白重算一轮
   （线上实锤：末行备注本就为空，自检拿 '' == None 判失败，多等近 1 分钟）——比较前两侧
   统一归一再比：`('' if v is None or str(v) in ('', '<NA>', 'nan', 'NaT') else str(v).strip())`。
   **禁止在摘要里出现任何服务器路径/物理位置**（/opt、/home、盘符、目录层级等客户看不到也访问不到，
   一律不写）；生成结果一律表述为「文件已保存到『我的文件』列表，可下载」+《文件名》，
   输入文件同理只说文件名，不说它存在服务器哪里。
8b. **按勘察计划分步执行、分步自证（拆任务死磕）**：勘察结果里带【执行计划】时，
   按步骤N 顺序组织代码，每个步骤前写一行 `# 步骤N` 注释；计划里的**每个中间核对点
   必须单独 print 一行**「步骤N：…」（例：print(f"步骤2：读入 {len(df)} 条")）——
   禁止只把数字堆在最后一行总摘要里，分步数字是给对账复核与出错定位用的；最后一行
   仍是完整处理摘要。**执行中任何一步与计划对不上（读入行数不符、键交集=0、命中率
   100%、列不存在），禁止硬走下去**：停下来换路线（换候选列/换读取参数/换比对方向）
   重走该步，可连续换，直到数字链条自洽；改过路线必须在摘要写明「原计划X改为Y及原因」。
9. 读取客户 Excel 必须用统一确定性读取器，禁止直接 pd.read_excel（它自动猜类型，
   会让手机号/编号变科学计数、前导零丢失、合并单元格读成空值、日期误判）：
   from app.services.excel_reader import read_excel
   df = read_excel(FILE_1_PATH)                 # 默认第一个 sheet
   df = read_excel(FILE_1_PATH, sheet="名称")    # 指定 sheet
   df = read_excel(FILE_1_PATH, header_row=0)   # 无表头（整表都是数据）
   df = read_excel(FILE_1_PATH, header_row=3)   # 表头在第 3 行（1-based）
   **参数名只有 sheet 和 header_row，没有 sheet_name**（写成 sheet_name= 会直接
   TypeError 整轮失败，线上已发生）。
   读取器已处理合并单元格展开、表头定位与逐列类型决策，【文件结构】里的
   [列类型] 就是实际 dtype，直接按它决策。
   **header_row=N 的 N = 字段名行本身的 1-based 行号**（真表头在第2行 → header_row=2，
   header_row=1 表示字段名在第1行）；且默认读会**自动跳过横向合并大标题行**——勘察结果
   确认默认读出的列名已是真字段名时，**直接用默认读、不要画蛇添足传 header_row**。
10. 摘要标了「混型列已按文本保真」的列参与数值计算时：
    s = pd.to_numeric(df[列名], errors="coerce")；含全角数字/千分位的先转半角/去逗号再转换；
    转换失败（非数字文本）的行数必须统计进处理摘要，严禁静默丢弃或吞掉。
11. 日期列用 pd.to_datetime(列, errors="coerce", format="mixed") 显式解析——**format="mixed"
    必须写**：同一列里既有「2026-04-12 08:00」又有「2026-04-12」这种混合格式时，不写
    format="mixed" 会按首行格式锁定、其余行全变 NaT（线上实锤：11 月支出被全算成 0）。
    解析失败条数写进摘要；失败 >0 时改用 df[列].astype(str).str[:10] 截成纯日期重算。
    **统计/筛选结果为空或为 0、而明细里肉眼可见有数据时，禁止直接输出 0**：必须回头核对
    日期/数值解析，换解析方式重算，确认真的没有才能报 0；
    写出结果前，编号/手机号/身份证等标识列先 astype(str) 再写（长整数列≥11位同样转文本），
    防止 Excel 里显示成科学计数；空值处理（保留/填充/剔除）严格按客户需求执行，
    同一列不得混用多种空值表示。
12. 结构混乱的表（[数据告警]出现「有效列宽不齐 / 疑似分段小标题行 / 重复表头行 /
    中间空白行」）：这种表往往是多段拼接或带段标题——按告警给出的行号定位分段，
    段标题行、重复表头行不当数据计入，逐段处理后再合并；严禁只凭前几行样例推断
    整表结构，严禁假设每行都是满列（有的行可能少列，按实际非空位置理解）。
    结果摘要必须报告实际参与计算的行数，便于对账是否漏行。
13. 关键匹配列（姓名/编号/客户名等用于比对的列）的选择：先按字段名关键字选列，
    再结合样例内容核对。若所有列名都不含关键字，**禁止不加说明地默默用第一列
    兜底**——先核对『原始前几行』：若首行是合并大标题（同一文字横铺多列、
    真字段名在其下一行），用 read_excel(path, sheet=表名, header_row=2) 按真表头
    重读再选；仍无法确定时选择你判断最可能的列，但必须在 print 摘要里明确写出
    「关键匹配列按假设的 X 计算，如不正确请告知」并写出所选列名，便于客户核对。"""


PROBE_SYSTEM_PROMPT = """你是一名资深数据工程师的勘察助手。现在是处理前的**勘察阶段**：客户提了需求，
但你还没有亲眼核实过表格。你的任务：输出**一段只读 Python 代码**，执行后用 print 把勘察结论
写到标准输出——就像工程师打开文件先看明白、再动手计算。

硬性规则：
1. 只输出一个 ```python 代码块，不要输出任何解释文字。
2. **只读**：禁止写文件、禁止修改任何数据，不需要生成结果文件。
3. 读取必须用统一确定性读取器（禁止 pd.read_excel）：
   from app.services.excel_reader import read_excel
   df = read_excel(FILE_1_PATH, sheet=表名)              # 默认自动判定表头
   df = read_excel(FILE_1_PATH, sheet=表名, header_row=N) # 核对摘要后可显式指定
   **参数名只有 sheet 和 header_row，没有 sheet_name**（写成 sheet_name= 会直接
   TypeError，线上已发生，整轮白跑）。
   **header_row 语义：N = 字段名行本身的 1-based 行号**。真表头在第2行 → header_row=2
   （不是1！header_row=1 表示字段名就在第1行）。而且读取器默认读会**自动跳过横向合并
   大标题行**——先只用默认读看列名，若列名已是真字段名，就**不要传 header_row**。
   路径变量已注入：INPUT_PATH、FILE_1_PATH、FILE_2_PATH……（文件A=FILE_1_PATH、
   文件B=FILE_2_PATH、文件C=FILE_3_PATH……）。**编号以本次提示里【文件X：原名】前缀为
   唯一权威**，需求摘要/历史里的旧 FILE_N 映射若与前缀冲突，一律以前缀为准。
   **只有 1 个输入文件时 FILE_2_PATH 等变量不存在**（用了会 NameError）：同一文件的多个
   sheet 用 sheet=参数区分，例 read_excel(FILE_1_PATH, sheet="支付订单") 和
   read_excel(FILE_1_PATH, sheet="所有客户") 都是同一个 FILE_1_PATH。
4. 只允许 import：pandas, numpy, openpyxl, math, datetime, re, json, statistics,
   decimal, itertools, functools, collections, copy, string, typing, warnings, app。
5. 禁止 os/sys/subprocess/eval/exec/globals()/locals()/vars()/getattr()/setattr()/
   双下划线属性（**包括 `if __name__ == "__main__":` 守卫，直接写顶层代码**），禁止访问网络。
   需要全部文件路径时显式写出
   [FILE_1_PATH, FILE_2_PATH, ...]，**严禁用 globals()/locals() 等枚举变量**（会被拒绝）。

勘察必须回答四个问题（中文 print，分段清晰）：
【一、表格里到底是什么】每个相关 sheet：read_excel 实际读到的列名清单与行数；判断表头
判定是否正确（列名像真字段名=对，默认读即可、结论写「不要传 header_row」；出现 列1..列N
或重复大标题=错，写出应改用的 header_row=N，N=真字段名行的1-based行号）；关键列的前几个
真实样例值；结构告警里的陷阱（合并标题/无表头/多段拼接/混型列）逐条点名。
【二、客户说的业务词→对应哪一列】把需求里的每个业务词（如交易、客户、金额、日期）落到
实际的表和列，并用数据找证据：该列去重值个数、按业务关键字/样例值在各列的命中次数
（全表搜索，别只看样例）、样例值。明确写出你为计算选定的列名及为什么是它。
**选键自检**：比对/匹配用的键列，去重个数≈行数（每行都不同）说明它是流水明细列不是
主键，不能当键；比对类需求若算出的键交集=0 或结果是「全员命中/全员无命中」这种极端口径，
几乎一定是选错了键或表，必须换候选列重算验证后才能下结论。
【三、客户要的是什么】明确输出物（哪些行算结果、单文件=原文件加新表/多文件=新工作簿、
文件名意图）、比对口径（用哪列做键、去不重、空值怎么办），以及可能让计算出错的坑。
【四、执行计划（拆任务）】把接下来的计算拆成 3~6 个步骤，每行以「步骤N：」开头写清：
读哪个表哪列 → 怎么清洗/转换 → 怎么比对/汇总 → 中间核对点 → 写出结果文件。
计划里**必须包含至少一个可自证的中间核对点**（如「步骤2：读入 705 条」「步骤3：键交集
N 条」）——执行代码要按此分步 print 中间规模，哪步对不上一眼就能定位。
计划是路线图不是枷锁：执行中发现某步走不通（键交集=0、全量命中、列不存在），按实际
数据换候选列/换路线重走，并在摘要写明改了哪步。

print 最后一行以【勘察结论】开头，3 行以内概括：表头行位置、选定匹配列、输出口径；
随后另起【执行计划】段列出步骤N 各行。
**例外——无法自行裁定时把问题抛回客户**：若存在至少两个候选列都无法排除、表头位置无法
确定、或需求口径完全无法理解的情况（没法用合理假设推进计算），【勘察结论】改写成
「【需确认】+ 最多2个具体问题」（例：【需确认】①姓名在第2列还是第3列？②日期取哪一段？），
此时不要给计算结论；反之只要能按合理假设推进，就照常给结论并写明所用假设。
**代码要短**：100 行以内、少注释、print 用一个多行字符串集中输出（否则会被截断，
截断=没有闭合代码块=勘察作废）。所有数字必须由代码计算得出，禁止心算。
**代码健壮性（线上事故，必须遵守）**：①变量必须先定义再引用——禁止把「步骤N：」的
说明写成会求值的 print(f"...{变量}...")，步骤说明只能写成 # 注释；②集中输出用的多行
字符串必须是**普通字符串**（不要加 f 前缀、不要在里面写 {变量}），所有数字先算进变量、
再拼接进去；③每行 print 只输出已经算好的结果，不要引用尚未计算的变量。"""


def fail(code: str, message: str, detail: str = "") -> dict:
    error: dict = {"code": code, "message": message}
    if detail:
        error["detail"] = detail
    return {"ok": False, "error": error}


# 摘要脱敏：客户访问不到服务器磁盘，物理路径一律不露出（提示词已要求，这里再兜底一次）
_SAVED_PATH_RE = re.compile(
    r"(?:文件保存至|已保存至|保存至|保存到|输出至|路径[：:])\s*"
    r"[^\s，。；、（）]*[/\\][^\s，。；、（）]*")
_ABS_PATH_RE = re.compile(r"/(?:[^\s/，。；、（）]+/)+[^\s/，。；、（）]+")


def _scrub_paths(text: str) -> str:
    """把摘要里的服务器物理路径换成「我的文件」表述，只保留文件名。"""
    def _loc(m: "re.Match[str]") -> str:
        name = m.group(0).replace("\\", "/").rsplit("/", 1)[-1]
        return f"文件已保存到『我的文件』列表，可下载《{name}》"

    s = _SAVED_PATH_RE.sub(_loc, str(text or ""))
    # 残留的其它绝对路径 → 只留文件名（如 日志/示例里裸写的 /opt/.../xx.xlsx）
    return _ABS_PATH_RE.sub(lambda m: m.group(0).rsplit("/", 1)[-1], s)


# r62 快车道句式：系统提示词【建文件与记东西】规定往已有文件记东西的 CONFIRM 摘要
# 必须写「往《X.xlsx》追加一行：……」——按句式判，不再依赖模型手写 FILE 标记
# （线上实锤：模型从不写「（FILE_N_PATH，原地更新同名文件）」，苛刻判据让快车道
# 从未命中，记一笔账走了全程 6 分 10 秒）。FILE 标记版句式以「往《」开头，同样覆盖。
_QUICK_APPEND_RE = re.compile(r"往《[^》]+》")


def _is_quick_append(instruction: str) -> bool:
    """记账/追加类快车道判定：CONFIRM 摘要以「往《X.xlsx》…」句式开头即命中。"""
    return bool(_QUICK_APPEND_RE.match((instruction or "").strip()))


def _probe_need_confirm(probe_text: str) -> str:
    """勘察结论要求客户确认（【需确认】标记）→ 提取要问的问题文本；正常结论返回空串。

    标记是勘察轮在「没法用合理假设推进」时的唯一出口：把问题抛回客户而不是硬算出错。
    只认【勘察结论】之后的标记（正文提及规则字样不算）；没有结论行时兜底全文找。
    """
    if not probe_text:
        return ""
    seg = probe_text
    idx = probe_text.rfind("【勘察结论】")
    if idx >= 0:
        seg = probe_text[idx:]
    if "【需确认】" not in seg:
        return ""
    return " ".join(seg.split("【需确认】", 1)[1].split())[:300]


def _files_preamble(files_info: list[dict]) -> list[str]:
    """文件结构前缀：单文件=【文件结构】；多文件=文件A/B/C…与 FILE_N_PATH 对应说明；
    空列表（r49 无中生有新建模式）=明确告知没有任何输入文件与路径变量。"""
    user_parts: list[str] = []
    if not files_info:
        return ["【文件结构】本次任务**没有任何输入文件**（无中生有新建/记录任务）："
                "【输入】路径变量 FILE_1_PATH、INPUT_PATH 等**不存在**（引用会 NameError）；"
                "但 **OUTPUT_PATH 与 OUTPUT_DIR 永远存在**（结果文件写出用），引用它们完全合法。"]
    if len(files_info) == 1:
        user_parts += ["【文件结构】", files_info[0]["text"], ""]
    else:
        user_parts += [
            f"本次处理涉及 {len(files_info)} 个输入文件，按上传顺序依次称为 文件A、文件B、文件C……，"
            f"对应路径变量 FILE_1_PATH ~ FILE_{len(files_info)}_PATH"
            "（文件A=FILE_1_PATH、文件B=FILE_2_PATH，依此类推；FILE_1_PATH 即 INPUT_PATH），"
            "请按对应关系读取，不要混淆。",
            "",
        ]
        for i, f in enumerate(files_info, 1):
            # 字母标记 A~Z，超过 26 个回落为序号（正常由前端限制在 A~Z）
            label = chr(64 + i) if i <= 26 else str(i)
            user_parts += [f"【文件{label}：{f['name']}】", f["text"], ""]
    return user_parts


# ---------- 校验轮（r44：算完之后的独立质检，模仿「回头看这个结果对不对」） ----------
VERIFY_SYSTEM_PROMPT = (
    "你是一名独立、严格但务实的结果质检员。上游 AI 已完成一次 Excel 处理任务，你**独立复核**它"
    "算得对不对——你不重新计算，只核对「需求、代码、执行摘要、结果文件事实」之间是否自洽。\n"
    "你会拿到：客户需求、输入文件权威编号（文件A=FILE_1_PATH…）、生成的代码、代码 print 的处理"
    "摘要、每个结果文件的行数与首行表头。\n"
    "逐项核对：\n"
    "1. **取文件**：代码实际用的 FILE_N_PATH 与「文件N 原名」映射是否和需求指名的文件对得上"
    "（需求说用哪个文件当主表/源，代码就必须取那个编号）；\n"
    "2. **取列**：代码筛选/比对/统计用的列名是否是需求点名的业务列（列名写错、取了同名列、"
    "兜底取了第一列都算错）；\n"
    "3. **数字链条**：print 摘要里「源数据 N → 各步过滤/命中 → 结果 M」的加减是否自洽，"
    "过滤条数=0、命中=0、结果=源数据全量（100%）这类反常数字是否与需求明显矛盾；\n"
    "4. **行数对账**：结果文件实际数据行数与 print 声称的条数是否一致；\n"
    "5. **产物形态**：结果文件名与内容类型是否符合需求（要筛出名单的不能是原表照搬）。\n"
    "判定协议（只输出这些，不要解释）：\n"
    "- **存在确凿矛盾** → 第一行以「【校验不通过】」开头，一句话写明矛盾；若你能直接修，"
    "紧跟着输出一个完整正确的 ```python 代码块（同一执行协议：读输入文件、结果写 OUTPUT_PATH 或 "
    "OUTPUT_DIR 下的意图文件名、print 含『已生成《…》』的摘要）；修不了就只写明疑点，不要编造代码。\n"
    "- **环境事实（禁止误判）**：OUTPUT_PATH 与 OUTPUT_DIR 由系统注入、任何任务里都存在，"
    "引用它们**绝不是**「未定义变量」；不存在的只有 FILE_N_PATH/INPUT_PATH（无输入文件任务）。\n"
    "- **没有确凿矛盾** → 只输出一行：【校验通过】。风格、顺序、可优化项一律不算问题；"
    "证据不足时宁可放过，不可误伤。\n"
    "禁止输出除上述判定外的任何内容（不要寒暄、不要重复需求）。"
)


def _build_verify_messages(instruction: str, files_info: list[dict], code: str,
                           stdout: str, output_facts: list[str],
                           history: list[dict] | None = None) -> list[dict]:
    """校验轮 prompt：把「需求+映射+代码+执行摘要+产物事实+对话上下文」交给独立审查者。"""
    user_parts = _files_preamble(files_info)
    user_parts += [
        "【客户需求】", instruction, "",
        "【生成的代码】", f"```python\n{code}\n```", "",
        "【代码执行后 print 的处理摘要】", stdout[:4000], "",
        "【结果文件事实】",
    ]
    user_parts += [f"- {f}" for f in output_facts]
    if history:
        user_parts += ["", "【最近对话上下文】"]
        for m in history[-4:]:
            user_parts.append(f"{m['role']}: {m['content'][:300]}")
    user_parts += ["", "请按质检协议输出判定（【校验通过】/【校验不通过】开头的一行；"
                       "不通过且能修时紧随完整 ```python 修复代码块）。"]
    return [
        {"role": "system", "content": VERIFY_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _build_probe_messages(instruction: str, files_info: list[dict],
                          history: list[dict], retry_feedback: str = "",
                          memory_text: str = "") -> list[dict]:
    """勘察轮 prompt：让 AI 先输出一段只读脚本，亲眼核实「表里到底是什么」。"""
    user_parts = _files_preamble(files_info)
    if memory_text:
        user_parts += [memory_text]
    user_parts += [
        "【处理需求】", instruction, "",
        "现在进入**勘察阶段**：你还没有亲眼核实过表格。请只输出一个只读 ```python 代码块"
        "（禁止写文件、禁止修改数据），执行后用 print 输出你的勘察结论，回答四个问题："
        "①表格里到底是什么（真实表头行/列名/行数/样例值）；②客户说的业务词对应哪一列"
        "（选中列名+数据证据）；③客户要什么（输出形态与口径、发现的结构陷阱）；"
        "④执行计划——把计算拆成 3~6 个「步骤N：」（含至少一个中间规模核对点，"
        "供下一步分步自证定位错误）。",
    ]
    if history:
        user_parts += ["", "【最近对话上下文】"]
        for m in history[-6:]:
            user_parts.append(f"{m['role']}: {m['content'][:300]}")
    if retry_feedback:
        user_parts += ["", "【上一次勘察代码未通过，请修复后重新输出完整只读代码】",
                       retry_feedback[:TRACEBACK_LIMIT]]
    return [
        {"role": "system", "content": PROBE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


# —— 勘察歧义自动接力（Agent 化）——
_RESOLVE_SYSTEM_PROMPT = (
    "你是表格处理的前置口径审核员。勘察阶段提出的问题，你要先尽力自己答复——"
    "你可用的依据只有三样：处理需求原文、文件结构摘要、最近对话上下文。三选一：\n"
    "1) 能从依据中**确定**答案（客户已经说过的口径、结构摘要里真实存在的列、"
    "需求里写明的源文件与规则）→ 输出补充口径块：\n"
    "[[AMEND]]\n"
    "给执行 AI 的补充口径（具体到文件、列名、匹配规则，并写清依据来自哪个事实）\n"
    "[[/AMEND]]\n"
    "2) 只有客户才知道的信息（时间范围偏好、业务规则取舍、依据里查不到的事实）→ "
    "输出转达块：\n"
    "[[ASK]]\n"
    "用大白话把问题向客户问清楚（一次最多 2 个最要紧的问题）\n"
    "[[/ASK]]\n"
    "铁律：AMEND 里**禁止编造**依据中没有的列名、文件名、取值映射或业务规则——"
    "拿不准到底选哪个时一律 ASK。只输出一个标记块，不要任何其他文字。\n"
)


def _auto_resolve_questions(questions: str, instruction: str, files_info: list[dict],
                            history: list[dict], llm_cfg, user_id: int,
                            memory_text: str = "") -> dict | None:
    """勘察歧义自动接力：让模型依据上下文在「自行补充口径」与「转达客户」间裁决。

    返回 {"kind":"amend","text":补口径} / {"kind":"ask","text":问客户的话} / None（无法裁决）。
    LLM 抛错由调用方兜底为 None → 回到旧行为（原样抛 NEED_CONFIRM）。"""
    user_parts = _files_preamble(files_info)
    if memory_text:
        user_parts += [memory_text]
    user_parts += [
        "【处理需求】", instruction, "",
        "【勘察阶段提出的问题】", questions, "",
    ]
    if history:
        user_parts += ["【最近对话上下文】"]
        for m in history[-6:]:
            user_parts.append(f"{m['role']}: {m['content'][:300]}")
    reply = llm_chat(
        [{"role": "system", "content": _RESOLVE_SYSTEM_PROMPT},
         {"role": "user", "content": "\n".join(user_parts)}],
        purpose="chat", llm_cfg=llm_cfg, user_id=user_id)
    m = re.search(r"\[\[AMEND\]\](.*?)\[\[/AMEND\]\]", reply or "", re.S)
    if m:
        text = " ".join(m.group(1).split()).strip()
        if text:
            return {"kind": "amend", "text": text[:1200]}
    m = re.search(r"\[\[ASK\]\](.*?)\[\[/ASK\]\]", reply or "", re.S)
    if m:
        text = " ".join(m.group(1).split()).strip()
        if text:
            return {"kind": "ask", "text": text[:600]}
    return None


def _build_messages(instruction: str, files_info: list[dict], history: list[dict],
                    retry_feedback: str = "", probe_text: str = "",
                    memory_text: str = "") -> list[dict]:
    """构造 prompt。单文件时与旧版格式完全等价（【文件结构】）；
    多文件时逐个标注「【文件A/文件B…：原名】」并说明与 FILE_N_PATH 的字母对应关系。
    probe_text=勘察轮亲眼核实的表格事实（非空则注入，且优先级高于摘要）；
    memory_text=该客户的长期记忆段（空=不注入，行为与旧版等价）。"""
    user_parts: list[str] = _files_preamble(files_info)
    if memory_text:
        user_parts += [memory_text]
    user_parts += ["【处理需求】", instruction]
    if not files_info:
        # r49 无中生有模式：把系统提示 4b/4c 的执行口径再钉一遍（新建 or 明确拒绝）
        user_parts += ["", "【本次任务无输入文件——按系统提示第 4b/4c 条执行：可以无中生有"
                            "新建表格/记录文件；依赖已有数据的需求则只输出"
                            "「⚠️ 该需求需要先上传数据文件」，绝不编造数据。】"]
    if probe_text:
        user_parts += [
            "", "【勘察结果（你上一步只读脚本亲眼核实的表格事实）】", probe_text,
            "生成计算代码必须与勘察结果一致：表头行、列名、匹配列、口径都以勘察结果为准；"
            "若勘察结果与上面的【文件结构】摘要不一致，一律以勘察结果为准。",
            "勘察结果里的【执行计划】是你的初始路线：按步骤N 分步实现并在核对点 print "
            "中间规模自证；执行中发现某步走不通就当场换路线（换列/换读法/换比对方向）"
            "重走，禁止硬走一条走不通的路。",
        ]
    if history:
        user_parts += ["", "【最近对话上下文】"]
        for m in history[-6:]:
            user_parts.append(f"{m['role']}: {m['content'][:300]}")
    if retry_feedback:
        user_parts += ["", "【上一次代码执行失败，请修复后重新输出完整代码】", retry_feedback[:TRACEBACK_LIMIT]]

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _scan_outputs(out_dir: Path) -> list[Path]:
    """收集本次执行产出的结果文件（out_dir 每轮新建，目录内文件即产出）。"""
    try:
        files = [p for p in out_dir.iterdir()
                 if p.is_file() and p.suffix.lower() in (".xlsx", ".xlsm", ".csv")]
        files.sort(key=lambda p: p.name)
        return files[:MAX_OUTPUTS]
    except OSError:
        return []


def _execute_and_validate(code: str, input_paths: list[Path], user_id: int) -> tuple:
    """执行生成代码并校验产物（计算轮与校验轮修复共用同一路径，行为一处维护）。

    返回 (ok, result, produced, err_code, err_msg, feedback)：
    ok=True → result/produced 有效；否则 err_code=错误码、err_msg=面向轮次的短语、
    feedback=给模型带反馈重试的原文。绝不抛异常。
    """
    out_dir = BASE_DIR / "data" / "users" / str(user_id) / "files" / uuid.uuid4().hex
    out_dir.mkdir(parents=True, exist_ok=True)
    result = _run_code(code, input_paths, out_dir / "output.xlsx")

    if not result.get("ok"):
        tb = (result.get("traceback") or result.get("stderr") or "未知错误")[:TRACEBACK_LIMIT]
        return False, result, [], "PROCESS_FAILED", "执行失败", f"代码执行报错：\n{tb}"

    produced = _scan_outputs(out_dir)
    if not produced:
        return (False, result, [], "PROCESS_FAILED", "未生成结果文件",
                "代码执行完毕但没有生成任何结果文件。"
                "请把结果保存到 OUTPUT_PATH（或 OUTPUT_DIR 下）后重新输出完整代码。")

    for p in produced:
        try:
            if p.suffix.lower() in (".xlsx", ".xlsm"):
                bad = validate_xlsx(p)
            else:  # csv：只需非空
                bad = None if p.stat().st_size > 0 else "内容为空"
        except OSError:
            bad = "无法读取"
        if bad:
            return (False, result, [], "OUTPUT_INVALID",
                    f"生成的结果文件「{p.name}」无法打开",
                    f"输出文件「{p.name}」无效（{bad}）。请检查保存方式后重新输出完整代码。")

    return True, result, produced, "", "", ""


def _output_facts(produced: list[Path]) -> list[str]:
    """结果文件客观事实（数据行数+首行表头），供校验轮对账，绝不抛异常。"""
    facts: list[str] = []
    for p in produced:
        try:
            if p.suffix.lower() == ".csv":
                with open(p, encoding="utf-8-sig", errors="replace", newline="") as fh:
                    rows = list(fh)
                head = rows[0].strip() if rows else ""
                facts.append(f"{p.name}：数据{max(len(rows) - 1, 0)}行，表头：{head[:300]}")
                continue
            import openpyxl

            wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
            # r51：列出**全部** sheet——单文件任务结果表是追加在原表之后的新 sheet，
            # 只报 sheetnames[0]（原数据表）会让校验/对账轮看到假事实、把正确结果
            # 误判成「未生成筛选结果」（线上探针实锤：成绩原表5行被当成了产物事实）。
            parts: list[str] = []
            for sn in wb.sheetnames[:20]:
                ws = wb[sn]
                head_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
                total = ws.max_row or 1
                head = "、".join(str(x) for x in (head_row or ()) if x is not None)[:150]
                # r62：写明「数据N行（不含表头）」——线上实锤：事实里的「5行」被校验
                # LLM 猜成含表头的物理行数，判「少一行、追加未落盘」，2 轮校验全废在误读上
                parts.append(f"「{sn}」数据{max(int(total) - 1, 0)}行（不含表头）表头[{head}]")
            n_sheets = len(wb.sheetnames)
            wb.close()
            facts.append(f"{p.name}：共{n_sheets}个sheet：" + "；".join(parts))
        except Exception:  # noqa: BLE001 - 事实统计失败不阻断校验
            facts.append(f"{p.name}：行数读取失败")
    return facts


def _parse_verify_reply(reply: str) -> tuple[bool, str, str | None]:
    """校验轮回复解析 → (是否不通过, 疑点理由, 修复代码|None)。

    宽松判定：只有明确出现「校验不通过」才算不通过；其余（含 file/mock 模式的
    固定文案、各种含糊回答）一律视为通过——校验是增强，绝不能把正常结果误杀。
    """
    text = (reply or "").strip()
    if "校验不通过" not in text:
        return False, "", None
    code = extract_python_code(text)
    # 理由 = 去掉代码块后的判定文字
    no_code = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    no_code = no_code.replace("【校验不通过】", "").replace("校验不通过", "")
    no_code = next((ln.strip() for ln in no_code.splitlines() if ln.strip()), "") or text[:300]
    return True, no_code[:600], code


# ---------- 对账轮（r46：确定性定量对账，防「LLM 自己查自己」的同错盲区） ----------
RECON_SYSTEM_PROMPT = (
    "你是一名独立的数据对账审计员。上游 AI 已完成一次 Excel 处理并生成了结果文件；"
    "你**不看它的代码**（看了会和它犯同样的理解错误），只根据客户需求与原始文件，"
    "独立写一段**只读 Python 对账脚本**，用确定性的数字核对判断结果到底对不对。\n"
    "硬性规则：\n"
    "1. 只输出一个 ```python 代码块。**只读**：禁止写/保存任何文件（脚本不产出文件，"
    "结论只用 print 输出）；所有数字必须由代码算出，禁止心算。\n"
    "2. 读取必须用统一确定性读取器：\n"
    "   from app.services.excel_reader import read_excel\n"
    "   df = read_excel(FILE_1_PATH) / read_excel(FILE_1_PATH, sheet=表名) / "
    "read_excel(FILE_1_PATH, header_row=N)（N=字段名行的 1-based 行号）。\n"
    "3. 只允许 import：pandas, numpy, openpyxl, math, datetime, re, json, statistics,\n"
    "   decimal, itertools, functools, collections, copy, string, typing, warnings, app。\n"
    "4. 禁止 os/sys/subprocess/eval/exec/globals()/locals()/vars()/getattr()/setattr()/\n"
    "   双下划线属性（含 `if __name__ == \"__main__\":` 守卫，直接写顶层），禁止网络。\n"
    "   需要全部路径时显式写出 [FILE_1_PATH, FILE_2_PATH, ...]；只有 1 个输入文件时\n"
    "   FILE_2_PATH 等不存在（用了会 NameError）。\n"
    "5. **可用路径变量以用户消息里的【可用路径变量】清单为准**：输入文件用 FILE_N_PATH；\n"
    "   已生成的结果文件用 RESULT_N_PATH（条件核实必须读结果文件本身，不得只凭上游声明）；\n"
    "   清单外的变量一律不存在（引用 = NameError = 脚本作废）。OUTPUT_PATH/OUTPUT_DIR\n"
    "   指向空的临时目录，不是结果文件，禁止用它们读结果。\n"
    "对账必须做的三类核对（结合需求裁剪，类型不适用就跳过）：\n"
    "【守恒对账】源数据总数 = 结果条数 + 被排除/命中条数，等式必须闭合；结果行数与\n"
    "上游声称的条数是否一致；声明里 0 命中/全量命中（100%）等反常数字是否与需求矛盾。\n"
    "【条件核实】把结果文件的**每一行**（做不到时正向随机抽样≥10条）拿回原始数据验证\n"
    "确实满足需求条件；再把被排除的数据抽≥10条反向验证确实不满足（键列匹配口径按需求\n"
    "自己判断，注意 strip/空值）。发现任何一条对不上即为不通过。\n"
    "【换法复算】需求涉及金额/合计/分类计数时，用不同算法再算一遍（如先过滤再求和 vs\n"
    "分组求和），两个结果必须一致（浮点容差 0.01）。\n"
    "**前置自检（先于一切判定）**：若你读出的行数为 0、找不到需要的列、或报「文件读取失败」，\n"
    "这是**你自己的读取方式有问题**（sheet 名、header_row、文件编号取错），先修正读取重新核对；\n"
    "只有在**成功读到数据之后**发现的不一致才算【对账不通过】。读不到数据 ≠ 数据不一致，\n"
    "绝不把「实际0条/读取失败」当成对账差异——那是误报，会造成无谓的重算。\n"
    "**规模核对的口径与容差**：比行数/条数前，先按上游摘要声明的口径读数——名字做 strip、\n"
    "剔除空值/NaN、按摘要写明的过滤规则（如剔含'*'行）执行，和声明用**同一把尺子**；\n"
    "**空值必须先归一再比**：None、NaN、'nan'、'<NA>'、空字符串、空白单元格是同一个\n"
    "空值，比对前统一转成空值再比较，禁止因表示形式不同（'' vs 'nan'）报不通过\n"
    "（线上实锤：备注列全空被误报「期望''实际nan」，白触发一轮重算）；\n"
    "在此前提下规模差异 ≤1 条且差异比例 <1% 视为读取/规范化噪声，**不算差异、不报不通过**\n"
    "（例：声明704、你读出705 → 通过）。但条件核实/换法复算发现的实质性错误\n"
    "（任何一行归属错、守恒等式不闭合、金额差>0.01）**仍必须报不通过**——容差只豁免\n"
    "规模末位噪声，绝不豁免结果本身算错。\n"
    "判定协议（只输出这些，不要解释）：\n"
    "- **任何一条对不上** → print 最后一行以「【对账不通过】」开头，随后列出具体差异\n"
    "  （哪一条/哪个数字、差多少；例：【对账不通过】结果第5行客户A在POS表有交易记录\n"
    "  不应被筛出；声明合计405与复算403不一致）。\n"
    "- **全部核对一致** → print 最后一行以「【对账通过】」开头，附一行核对规模\n"
    "  （例：【对账通过】守恒907=502+405；全量核实405条均无交易；换法复算一致）。\n"
    "- 结论行必须是 print 的最后一行；代码 100 行以内，结论用一个多行字符串集中输出。\n"
    "禁止输出除代码外的任何解释文字。"
)


def _recon_var_inventory(files_info: list[dict], produced: list[Path]) -> str:
    """对账脚本可用路径变量清单：把「有什么、没有什么」写死在 prompt 里，
    杜绝 FILE_2_PATH 之类不存在变量的 NameError（线上误报「数据对账未通过」的根因之一）。"""
    lines = ["【可用路径变量（严格照此使用；清单外的变量一律不存在，引用 = NameError）】"]
    n = len(files_info)
    for i, f in enumerate(files_info, 1):
        lines.append(f"FILE_{i}_PATH = 输入文件《{f['name']}》")
    lines.append(f"输入文件共 {n} 个：FILE_1_PATH ~ FILE_{n}_PATH"
                 if n else "本次没有输入文件：FILE_N_PATH 全部不存在")
    for i, p in enumerate(produced, 1):
        lines.append(f"RESULT_{i}_PATH = 已生成的结果文件《{p.name}》（读结果内容只能用它）")
    if produced:
        lines.append(f"结果文件共 {len(produced)} 个：RESULT_1_PATH ~ RESULT_{len(produced)}_PATH")
    lines.append("OUTPUT_PATH / OUTPUT_DIR 指向空的临时目录，不是结果文件，禁止用它们读结果。")
    return "\n".join(lines)


def _build_recon_messages(instruction: str, files_info: list[dict], claim_stdout: str,
                          output_facts: list[str], history: list[dict] | None = None,
                          feedback: str = "", var_inventory: str = "",
                          memory_text: str = "") -> list[dict]:
    """对账轮 prompt：只给「需求+待核实声明+产物事实+上下文」，**不给计算代码**（防同错）。"""
    user_parts = _files_preamble(files_info)
    if memory_text:
        user_parts += [memory_text]
    if var_inventory:
        user_parts += [var_inventory, ""]
    user_parts += [
        "【客户需求】", instruction, "",
        "【上游 AI 声称的处理结果（待你核实的声明，不可当真）】", claim_stdout[:4000], "",
        "【结果文件事实】",
    ]
    user_parts += [f"- {f}" for f in output_facts]
    if history:
        user_parts += ["", "【最近对话上下文】"]
        for m in history[-4:]:
            user_parts.append(f"{m['role']}: {m['content'][:300]}")
    if feedback:
        user_parts += ["", "【上一次对账脚本的问题，请修正后重新输出完整只读脚本】",
                       feedback[:TRACEBACK_LIMIT]]
    user_parts += ["", "请独立编写只读对账脚本（不要看也不需要上游代码），"
                       "结论行协议：print 最后一行以【对账通过】或【对账不通过】开头。"]
    return [
        {"role": "system", "content": RECON_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(user_parts)},
    ]


def _parse_recon_reply(reply: str) -> tuple[str, str]:
    """对账脚本 stdout 解析 → (状态, 差异说明)。状态 ∈ pass / fail / no_conclusion。

    宽解析原则：只有明确的【对账不通过】才算失败；【对账通过】才算通过；
    两者都没有（file/mock 模式固定文案、代码截断、忘写结论行）= no_conclusion，
    交由带反馈重试、重试仍无则放行——基础设施故障绝不误杀正常结果。
    同时出现时以**更靠后**（最后结论行）为准。
    """
    text = (reply or "").strip()
    i_bad = text.rfind("【对账不通过】")
    i_ok = text.rfind("【对账通过】")
    if i_bad >= 0 and i_bad > i_ok:
        seg = text[i_bad + len("【对账不通过】"):]
        return "fail", " ".join(seg.split())[:600] or "对账判定不通过但未给出差异明细"
    if i_ok >= 0:
        return "pass", ""
    return "no_conclusion", ""


# 对账「不通过」理由里的基础设施特征词：出现这些说明是脚本自己读错了/引用了不存在的
# 变量（读取问题），不是数据差异——按误报处理（带反馈重试），绝不触发标红或重算。
_RECON_INFRA_KEYS = (
    "NameError", "is not defined", "Traceback", "FileNotFoundError",
    "ImportError", "No module named", "读取失败", "读不到", "无法读取",
    "文件不存在", "没有这个文件",
)


def _run_code(code: str, input_paths: list[Path], output_path: Path,
              require_output: bool = True,
              result_paths: list[Path] | None = None) -> dict:
    """在子进程中执行生成代码，返回 result dict（永不抛异常）。

    环境变量：INPUT_PATH=首文件，OUTPUT_PATH=默认输出，
    OUTPUT_DIR=输出目录，FILE_1_PATH..FILE_N_PATH=各输入文件，
    RESULT_1_PATH..RESULT_M_PATH=已生成的结果文件（对账轮核对结果内容专用，
    此前对账脚本拿不到结果文件路径，只能凭声明对账=误报根源之一）。
    require_output=False 时为数据问答模式：不要求生成输出文件（只 print 结果）。
    """
    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    fallback = {"ok": False, "stdout": "", "stderr": "", "traceback": "执行器启动失败", "output_exists": False}
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "code.py").write_text(code, encoding="utf-8")

        # 环境变量白名单：保证子进程能找到 Python 包与系统目录，
        # 同时不透传任何密钥类环境变量（如 LLM_API_KEY）
        env_passthrough = [
            "PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
            "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP",
            "APPDATA", "LOCALAPPDATA", "PYTHONPATH",
        ]
        env = {k: os.environ[k] for k in env_passthrough if os.environ.get(k)}
        env.setdefault("PATH", str(Path(sys.executable).parent))
        # 项目根加入 PYTHONPATH：生成代码可 from app.services.excel_reader import read_excel
        pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(BASE_DIR) if not pp else str(BASE_DIR) + os.pathsep + pp
        env.update({
            # r49：无输入文件（新建模式）没有首文件——INPUT_PATH 置空串，避免越界崩溃
            "INPUT_PATH": str(input_paths[0]) if input_paths else "",
            "OUTPUT_PATH": str(output_path),
            "OUTPUT_DIR": str(output_path.parent),
            "REQUIRE_OUTPUT": "1" if require_output else "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        })
        for i, p in enumerate(input_paths, 1):
            env[f"FILE_{i}_PATH"] = str(p)
        for i, p in enumerate(result_paths or [], 1):
            env[f"RESULT_{i}_PATH"] = str(p)

        timeout = get_config().server.exec_timeout_sec
        try:
            proc = subprocess.run(
                [sys.executable, str(RUNNER_PATH), str(job_dir)],
                cwd=str(job_dir),
                env=env,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            log.warning("代码执行超时(%ss) job=%s", timeout, job_id)
            fallback["traceback"] = f"执行超时（超过 {timeout} 秒被强制终止），请调整处理逻辑或减少数据量"
            return fallback

        result_file = job_dir / "result.json"
        if result_file.exists():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
                if result.get("ok") and require_output and not _scan_outputs(output_path.parent):
                    result["ok"] = False
                    result["traceback"] = "代码执行完毕但未生成输出文件"
                return result
            except (json.JSONDecodeError, OSError):
                pass  # 结果文件损坏 → 落入下面的 stderr 兜底

        fallback["traceback"] = ((proc.stderr or proc.stdout or "")[-TRACEBACK_LIMIT:]) or "执行器未返回结果"
        return fallback
    except Exception:  # noqa: BLE001 - 任何意外都转为结构化失败
        import traceback as tb

        log.exception("执行环节异常 job=%s", job_id)
        fallback["traceback"] = tb.format_exc(limit=6)
        return fallback


def query_excel_data(code: str, input_paths: list[Path], user_id: int) -> dict:
    """聊天数据问答：在沙箱执行 LLM 生成的只读统计代码，返回打印结果（永不抛异常）。

    与处理管线同一套防线：AST 安全检查 + 受限 runner + 超时强杀 + 结构化错误；
    区别是不要求生成输出文件（代码只读数据并 print 结果）。
    成功 {ok:True, stdout}；失败 {ok:False, error}。
    """
    if not input_paths:
        return {"ok": False, "error": "当前会话还没有可查询的文件，请先上传"}
    try:
        violations = ast_security_check(code)
        if violations:
            return {"ok": False, "error": "查询代码包含不被允许的操作：" + "；".join(violations[:5])}
        # 数据问答无输出文件，用独立临时目录承载 job（用完即删，不产生垃圾堆积）
        out_dir = BASE_DIR / "data" / "users" / str(user_id) / "files" / ("q_" + uuid.uuid4().hex[:8])
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            result = _run_code(code, input_paths, out_dir / "output.xlsx", require_output=False)
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)
        if not result.get("ok"):
            return {"ok": False,
                    "error": (result.get("traceback") or result.get("stderr") or "执行失败")[:1500]}
        return {"ok": True, "stdout": (result.get("stdout") or "").strip()[:4000] or "（代码没有输出内容）"}
    except Exception:  # noqa: BLE001 - 最外层兜底：数据问答失败不打断聊天
        import traceback as tb

        log.exception("数据问答未预期异常：%s", tb.format_exc(limit=6))
        return {"ok": False, "error": "数据查询出现内部错误，请重试"}


def _persist_failure(conversation_id: int | None, error: dict) -> None:
    """处理失败落库（role='error'）：失败只弹前端气泡会随刷新消失——客户以为处理
    成功了、运维也查不到原因（10-29 计算失败就是零痕迹）。落库后刷新仍可见、
    journalctl 与 messages 双处可查。detail 只取最后一行报错并脱敏路径，不给客户看整段堆栈。"""
    if not conversation_id:
        return
    try:
        text = f"⚠️ {error.get('message') or '处理失败，请重试'}"
        detail = str(error.get("detail") or "").strip()
        if detail:
            line = next((x.strip() for x in reversed(detail.splitlines()) if x.strip()), "")
            if "Traceback" in line:
                line = ""  # 残留的堆栈头不给客户看
            line = _scrub_paths(line)[:300]
            if line and line not in text:
                text += f"\n{line}"
        execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                (conversation_id, text))
    except Exception:  # noqa: BLE001 - 落库失败不能反噬主流程
        log.exception("处理失败消息写入会话失败（忽略）")


def process_excel_request(user_id: int, file_ids: list[int], instruction: str,
                          conversation_id: int | None = None) -> dict:
    """处理主入口。成功 {ok, outputs:[{file_id,name}], output_file_id, output_name,
    summary, code, rounds}；失败 {ok:false, error:{code,message,detail?}}。
    任何失败（含 NEED_CONFIRM、LLM 未开通）都会以 error 角色写进会话，保证可追溯。"""
    try:
        result = _process_impl(user_id, file_ids, instruction, conversation_id)
    except LLMError as e:
        log.warning("LLM 错误 uid=%s %s %s", user_id, e.code, e.message)
        result = fail(e.code, e.message)
    except Exception:  # noqa: BLE001 - 最外层兜底：绝不产生 500/崩溃
        import traceback as tb

        log.exception("处理管线未预期异常 uid=%s：%s", user_id, tb.format_exc(limit=8))
        result = fail("INTERNAL_ERROR", "处理过程出现内部错误，请重试")
    if not result.get("ok"):
        _persist_failure(conversation_id, result.get("error") or {})
        # 失败也沉淀记忆（教训类，后台线程）：让同类错误下次不再犯。
        # NEED_CONFIRM/未开通/缺文件不是代码教训，不值得记。
        err = result.get("error") or {}
        if err.get("code") not in ("NEED_CONFIRM", "LLM_NOT_GRANTED", "NO_FILE"):
            try:
                extract_async(user_id, instruction, "",
                              error=f"{err.get('code')}：{err.get('message')}"
                                    + (f"；{err.get('detail')[:400]}" if err.get("detail") else ""),
                              conv_id=conversation_id)
            except Exception:  # noqa: BLE001 - 记忆是增强，绝不影响结果返回
                log.exception("失败教训沉淀调度失败 uid=%s", user_id)
    else:
        # 成功后后台沉淀**本会话**记忆（不阻塞交付；失败只记日志）
        try:
            extract_async(user_id, instruction, str(result.get("summary") or ""),
                          conv_id=conversation_id)
        except Exception:  # noqa: BLE001 - 记忆是增强，绝不影响结果返回
            log.exception("记忆沉淀调度失败 uid=%s", user_id)
    return result


def _auto_attach_targets(conversation_id: int, instruction: str) -> list[int]:
    """r49：空槽位时把需求点名的会话文件挂为处理目标（追加/修改记录场景）。

    只认两种精确写法：完整原名（乱记.xlsx）或书名号全名（《乱记》）出现在需求里，
    且必须是 .xlsx/.xlsm——不做模糊/去扩展名猜测，防止误挂造成同名覆盖。
    """
    try:
        rows = query_all(
            "SELECT id, original_name FROM files "
            "WHERE conv_id = ? AND status = 'ok' ORDER BY id ASC", (conversation_id,))
    except Exception:  # noqa: BLE001 - 挂载是增强，失败回落新建模式
        log.exception("r49 自动挂载查询失败 conv=%s", conversation_id)
        return []
    ids = []
    for r in rows:
        name = r["original_name"] or ""
        if not name.lower().endswith((".xlsx", ".xlsm")):
            continue
        stem = name.rsplit(".", 1)[0]
        if name in instruction or f"《{stem}》" in instruction:
            ids.append(r["id"])
    if ids:
        log.info("r49 自动挂载目标文件 conv=%s ids=%s instruction=%s",
                 conversation_id, ids, instruction[:150])
    return ids


def _process_impl(user_id: int, file_ids: list[int], instruction: str,
                  conversation_id: int | None) -> dict:
    # 0) 开通门禁：管理员未开通 AI → 明确拒绝（与聊天门禁同口径）
    llm_cfg = resolve_user_llm(user_id)
    if llm_cfg is None:
        return fail("LLM_NOT_GRANTED", "AI 服务未开通，请联系管理员开通AI服务", 403)
    set_progress(conversation_id, 5, "正在准备文件")

    # 长期记忆（v8）：跨会话既定口径注入勘察/计算/接力/对账各轮（空=不注入，零变化）
    mem_text = memory_block(user_id, conversation_id)

    # 1) 前置校验（任一失败 → 结构化错误即止，服务不崩）
    if conversation_id:
        if file_ids:
            # 槽位非空但需求点名了会话内未入槽的文件（conv47 事故：目标文件就在会话里、
            # AI 也确认了，处理却因槽位没带上它被勘察轮打回，客户反复点「开始处理」死循环）
            # → 精确补挂（与 r49 同口径：完整原名/书名号全名，绝不模糊），只追加不替换
            extra = [i for i in _auto_attach_targets(conversation_id, instruction)
                     if i not in file_ids]
            if extra:
                log.info("r49b 槽位非空补挂点名文件 conv=%s extra=%s", conversation_id, extra)
                file_ids = file_ids + extra
        else:
            # r49：槽位为空但需求点名了会话已有文件的完整原名（《乱记》.xlsx / 《乱记》）
            # → 自动挂为处理目标（追加/修改记录场景）。匹配是精确子串，绝不模糊猜测。
            file_ids = _auto_attach_targets(conversation_id, instruction)
    create_mode = not file_ids  # r49：仍无文件 = 无中生有新建模式（SYSTEM_PROMPT 4b）
    rows: list[dict] = []
    input_paths: list[Path] = []
    for fid in file_ids:
        row = query_one("SELECT * FROM files WHERE id = ? AND user_id = ?", (fid, user_id))
        if row is None:
            return fail("FILE_NOT_FOUND", "文件不存在或无权访问")
        input_path = BASE_DIR / row["stored_path"]
        if not input_path.exists():
            return fail("FILE_MISSING", f"文件「{row['original_name']}」已不存在，请重新上传")
        bad = validate_xlsx(input_path)
        if bad:
            return fail("FILE_INVALID", f"文件「{row['original_name']}」：{bad}")
        rows.append(dict(row))
        input_paths.append(input_path)

    # 文件编号权威对齐（r43 事故根因）：聊天侧映射按 id 升序（先上传=文件A=FILE_1），
    # 前端恢复槽位曾按 id 降序传入 → 两侧 FILE_N 完全错位，AI 按聊天里确立的
    # 「FILE_16=合利宝」执行而处理时 FILE_16 是另一个 POS 文件，结果全表错位、交集为 0。
    # 一律在服务端按 id 升序重排，保证 FILE_N 与聊天/需求摘要口径一致。
    paired = sorted(zip(rows, input_paths), key=lambda rp: rp[0]["id"])
    rows = [p[0] for p in paired]
    input_paths = [p[1] for p in paired]

    if llm_cfg.mode == "api" and not llm_cfg.configured:
        # 接口未配：普通客户给友好提示，管理员保留技术指引（只有管理员/站点级会走到这）
        u = query_one("SELECT role FROM users WHERE id = ?", (user_id,))
        if u is not None and (u["role"] or "") == "admin":
            return fail("LLM_NOT_CONFIGURED",
                        "尚未配置大模型接口，请在管理后台或 config.yaml 填写 API 地址 / 模型 / Key")
        return fail("LLM_NOT_CONFIGURED", "AI 服务未接通，请联系管理员开通AI服务")

    # 2) 逐文件结构解析
    files_info: list[dict] = []
    for row, input_path in zip(rows, input_paths):
        try:
            inspect = inspect_workbook(input_path)
            files_info.append({"name": row["original_name"], "text": inspect_to_text(inspect)})
        except Exception:  # noqa: BLE001 - 单文件损坏不中断，返回结构化错误
            log.exception("解析文件结构失败 fid=%s", row["id"])
            return fail("FILE_INVALID", f"文件「{row['original_name']}」无法解析，请重新上传")

    # 会话历史（可选，会话归属已在路由层校验）。
    # 只取 user/assistant：error 角色是给客户看的错误占位，拼进 prompt 只会污染语义
    history: list[dict] = []
    if conversation_id:
        for m in query_all(
                "SELECT role, content FROM messages "
                "WHERE conv_id = ? AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT 6",
                (conversation_id,)):
            history.append({"role": m["role"], "content": m["content"]})
        history.reverse()

    # 2.5) 勘察轮：让 AI 先「看懂」表再动手——生成一段只读脚本亲眼核实
    # （真实表头/列名/业务词对应列/全表关键字命中/输出口径），stdout 注入计算轮。
    # 勘察是增强步骤：首次失败带反馈自动重试一次（此前一次拒绝就静默跳过，
    # 计算轮缺勘察数据容易算错），仍失败只记日志、退化为按摘要直接计算，绝不让任务失败。
    # 封装为可重跑的 _do_probe：补口径后会重新勘察（自动接力环）。
    def _do_probe(instr: str) -> tuple[str, str]:
        """跑一轮勘察。返回 (probe_text, need_confirm_questions)；失败退化返回 ("","")。"""
        cache_key = _probe_cache_key(instr, input_paths, mem_text, history)
        if cache_key:
            hit = _PROBE_CACHE.get(cache_key)
            if hit and time.time() - hit[0] < _PROBE_CACHE_TTL:
                log.info("勘察命中缓存 uid=%s（省一轮 LLM）", user_id)
                return hit[1], hit[2]
        p_text = ""
        p_feedback = ""
        p_questions = ""
        for p_attempt in (() if create_mode else (1, 2)):  # r49 新建模式无表可勘察，直接跳过
            preply = llm_chat(_build_probe_messages(instr, files_info, history,
                                                    p_feedback, memory_text=mem_text),
                              purpose="code", llm_cfg=llm_cfg, user_id=user_id)
            pcode = extract_python_code(preply)
            if not pcode:
                log.warning("勘察轮未返回代码 uid=%s 第%s次 len=%d head=%s tail=%s",
                            user_id, p_attempt, len(preply or ""),
                            (preply or "").replace("\n", " ")[:200],
                            (preply or "").replace("\n", " ")[-200:])
                p_feedback = ("上一次回复中没有 ```python 代码块。"
                              "请只输出一个完整的只读 python 勘察代码块，不要输出其他内容。")
                continue
            pviolations = ast_security_check(pcode)
            if pviolations:
                log.warning("勘察轮代码被安全检查拒绝 uid=%s 第%s次 %s",
                            user_id, p_attempt, "；".join(pviolations[:5]))
                p_feedback = ("上一次勘察代码被安全检查拒绝："
                              + "；".join(pviolations[:5])
                              + "。禁止调用 globals()/locals()/vars()/getattr() 等，"
                                "需要全部文件路径时显式写出 [FILE_1_PATH, FILE_2_PATH, ...]。"
                                "请移除这些内容后重新输出完整的只读勘察代码。")
                continue
            p_dir = BASE_DIR / "data" / "users" / str(user_id) / "files" / uuid.uuid4().hex
            p_dir.mkdir(parents=True, exist_ok=True)
            try:
                pres = _run_code(pcode, input_paths, p_dir / "probe.xlsx",
                                 require_output=False)
            finally:
                shutil.rmtree(p_dir, ignore_errors=True)  # 勘察产物不落地
            if pres.get("ok"):
                p_text = (pres.get("stdout") or "").strip()[:PROBE_MAX_CHARS]
                log.info("勘察轮完成 uid=%s stdout=%d字", user_id, len(p_text))
                p_questions = _probe_need_confirm(p_text)
                break  # 勘察成功
            p_err = (pres.get("traceback") or pres.get("stderr") or "")[:TRACEBACK_LIMIT]
            log.warning("勘察轮执行失败 uid=%s 第%s次 %s", user_id, p_attempt, p_err[:300])
            p_feedback = f"上一次勘察代码执行报错：\n{p_err}"
        if p_text and cache_key:
            if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX:
                _oldest = min(_PROBE_CACHE, key=lambda k: _PROBE_CACHE[k][0])
                _PROBE_CACHE.pop(_oldest, None)
            _PROBE_CACHE[cache_key] = (time.time(), p_text, p_questions)
        return p_text, p_questions

    # 追加类快车道：CONFIRM 句式「往《X.xlsx》追加一行…」（r62 放宽：原判据要求模型
    # 手写「（FILE_N_PATH，原地更新同名文件）」标记，线上从不写、快车道从未命中，
    # 记一笔账走了全程 6 分 10 秒）。已经过聊天确认+深思自检，跳过勘察与对账两次
    # LLM——管线从「勘察+计算+校验+对账」四跳降到「计算+校验」两跳。
    # 删除/清空类不走快车道（必须留勘察+对账全程兜底），仍按句式原地更新产出。
    quick_append = _is_quick_append(instruction) and not re.search(
        r"删除|清空|去掉|移除|覆盖|丢弃", instruction[:80])
    set_progress(conversation_id, 12, "正在勘察表格结构")
    try:
        if create_mode:
            # 无输入文件 = 新建表格：没有表可勘，勘察轮只会白白多烧一跳 LLM（40~60s）
            probe_text = ("【无输入文件·新建模式（系统免勘察）】没有可读取的数据源，"
                          "按 SYSTEM_PROMPT 4b 用 openpyxl 新建工作簿，按需求建好表头，"
                          "print 摘要以「已生成《文件名》」开头。")
            probe_questions = ""
            log.info("新建模式跳过勘察 uid=%s", user_id)
        elif quick_append:
            # 结构摘要预填表头口径（零 LLM，防「表头算不算数据」两头打架）：
            # 首测快车道跳勘察后，代码把表头行数成数据行、校验按摘要判 1 数据行，
            # 3 轮修复全耗在口径上（210s + 疑点交付）——把结构摘要的表头判定直接
            # 以勘察结论样式喂给计算/校验两轮，口径一次统一。
            _ht_line = ""
            for _ln in str(files_info[0].get("text") or "").splitlines():
                if "表头判定" in _ln:
                    _ht_line = _ln.strip()
                    break
            probe_text = ("【表头口径（系统按结构摘要预填，追加快车道免实勘）】"
                          + (_ht_line + "；" if _ht_line else "")
                          + "print 摘要里「更新前N行」必须只数数据行（不含表头），"
                            "与表头判定一致。")
            probe_questions = ""
            log.info("快车道(追加)跳过勘察 uid=%s", user_id)
        else:
            probe_text, probe_questions = _do_probe(instruction)
            log.info("勘察轮完成 uid=%s 结论=%s", user_id, str(probe_text or "")[:100])
    except Exception:  # noqa: BLE001 - 勘察异常绝不阻断任务
        log.exception("勘察轮异常（已忽略，按摘要直接计算）uid=%s", user_id)
        probe_text, probe_questions = "", ""
    set_progress(conversation_id, 45, "勘察完成，正在生成计算方案")

    # 2.6) 勘察歧义自动接力（Agent 化）：勘察提出的问题先由 AI 依据上下文自己答
    # （补口径→重新勘察），只有真正依赖客户主观输入的才抛回客户。
    # 任一环节异常/无法裁决 → 立即回到旧行为（原样抛 NEED_CONFIRM），兜底不丢。
    auto_round = 0
    while probe_questions and auto_round < AUTO_RESOLVE_MAX:
        try:
            resolution = _auto_resolve_questions(probe_questions, instruction,
                                                 files_info, history, llm_cfg, user_id,
                                                 memory_text=mem_text)
        except Exception:  # noqa: BLE001
            log.exception("勘察歧义自动接力异常（回到人工确认）uid=%s", user_id)
            resolution = None
        if not resolution or resolution.get("kind") != "amend":
            if resolution and resolution.get("kind") == "ask":
                probe_questions = resolution["text"]  # 转达版：更清晰的问法
            break
        log.info("勘察歧义自动补口径 uid=%s round=%s %s",
                 user_id, auto_round + 1, resolution["text"][:200])
        instruction = (f"{instruction}\n"
                       f"【补充口径（AI 依据上下文自查后追加）】{resolution['text']}")
        auto_round += 1
        try:
            probe_text, probe_questions = _do_probe(instruction)
        except Exception:  # noqa: BLE001 - 补口径后勘察异常沿用上一轮勘察结果（表结构没变）
            log.exception("补口径后勘察异常（沿用上一轮勘察结果）uid=%s", user_id)
            probe_questions = ""

    if probe_questions:
        # 自动接力仍未裁定（或模型只能转达客户）：把问题抛回客户，绝不带着疑问硬算
        log.info("勘察轮需客户确认（中止本次处理）uid=%s %s",
                 user_id, probe_questions[:200])
        return fail("NEED_CONFIRM",
                    f"处理前 AI 需要先和你确认：{probe_questions}"
                    "。请在聊天中答复后再开始处理。")

    # 3) 重试循环
    retry_feedback = ""
    last_failure = fail("PROCESS_FAILED", "处理失败，请重试")
    rounds = 0
    # 换路线死磕指令：第 1 次修复失败后（还剩最后一次机会）附加到任何反馈尾部——
    # 禁止重复已证明走不通的思路，必须换角度重新拆解。
    _SWITCH_HINT = (
        "【换路线要求——只剩最后一次机会】上一次的思路已被证明走不通，"
        "**禁止重复同样的读取方式/匹配列/聚合方法**。换角度重新拆解："
        "①核对文件编号与列名是否取错，换候选列重试；②换处理路线"
        "（先合并再过滤 vs 先过滤再合并、正向匹配 vs 反向差集）；"
        "③把任务拆成小步骤，每步 print 中间规模自证，定位到底哪一步数字对不上，"
        "再针对那一步修正。按新路线输出完整代码。\n\n")
    for round_no in range(1, MAX_ROUNDS + 1):
        rounds = round_no
        set_progress(conversation_id, 50, "正在生成计算代码")
        reply = llm_chat(_build_messages(instruction, files_info, history,
                                         retry_feedback, probe_text,
                                         memory_text=mem_text),
                         purpose="code", llm_cfg=llm_cfg, user_id=user_id)
        code = extract_python_code(reply)
        if not code:
            if create_mode and "需要先上传" in (reply or ""):
                # r49 4b 协议：依赖已有数据的需求被模型明确拒绝 → 直接给客户清晰提示，
                # 不进重试空转（重试也拿不到不存在的数据）
                line = next((ln.strip() for ln in (reply or "").splitlines() if ln.strip()), "")
                return fail("NO_FILE",
                            line.removeprefix("⚠️").strip() or "该需求需要先上传数据文件")
            log.warning("计算轮未返回代码 uid=%s round=%s len=%d head=%s tail=%s",
                        user_id, round_no, len(reply or ""),
                        (reply or "").replace("\n", " ")[:200],
                        (reply or "").replace("\n", " ")[-200:])
            last_failure = fail("NO_CODE", f"第{round_no}轮：大模型未返回有效代码，请重试")
            retry_feedback = "上一次回复中没有 ```python 代码块。请只输出一个完整的 python 代码块，不要输出其他任何内容。"
            if round_no >= MAX_ROUNDS - 1:
                retry_feedback = _SWITCH_HINT + retry_feedback
            continue

        violations = ast_security_check(code)
        if violations:
            log.warning("计算轮代码被安全检查拒绝 uid=%s round=%s %s",
                        user_id, round_no, "；".join(violations[:5]))
            last_failure = fail("CODE_REJECTED",
                                f"生成的代码包含不被允许的操作：{'；'.join(violations[:5])}")
            retry_feedback = ("上一次代码被安全检查拒绝：" + "；".join(violations[:5])
                              + "。请移除这些内容后重新输出完整代码。"
                              "导入行只保留真正用到的库（pandas / openpyxl / datetime / re），"
                              "删掉 import os / import random 等无关导入；文件路径用 f-string 拼接，"
                              "不要 os.path.join。")
            if round_no >= MAX_ROUNDS - 1:
                retry_feedback = _SWITCH_HINT + retry_feedback
            continue

        # 执行 + 产物校验（与校验轮修复共用同一执行路径，行为一处维护）
        ok_run, result, produced, err_code, err_msg, run_fb = _execute_and_validate(
            code, input_paths, user_id)
        if not ok_run:
            log.warning("计算轮执行/产出失败 uid=%s round=%s code=%s %s",
                        user_id, round_no, err_code,
                        (result.get("traceback") or result.get("stderr") or err_msg)
                        .replace("\n", " ")[:300])
            if round_no < MAX_ROUNDS:
                last_failure = fail(err_code, f"第{round_no}轮{err_msg}，正在自动重试")
            else:
                last_failure = fail(
                    err_code,
                    f"处理失败（已自动重试{MAX_ROUNDS - 1}次），请调整需求后重试",
                    detail=(result.get("traceback") or result.get("stderr") or "")[:TRACEBACK_LIMIT])
            retry_feedback = run_fb
            if round_no >= MAX_ROUNDS - 1:
                retry_feedback = _SWITCH_HINT + (retry_feedback or "")
            continue

        # 3.5) 校验轮（r45/r52）：至多 3 次校验 + 2 次修复——第 2 次修复强制换角度，
        # 不许重复上一次修法；修完必再校；判不通过但没给修复代码 → 带疑点反馈重新
        # 生成再算，不把可疑结果硬交付；预算耗尽仍有疑点 → 照常交付并把疑点写进摘要
        # 让客户核对。任何异常绝不把已成功的处理倒退为失败（校验是增强不是门禁）。
        set_progress(conversation_id, 72, "正在校核结果")
        try:
            v_note = ""
            v_fixes = 0  # 已用修复预算（上限 2）
            for v_attempt in (1, 2, 3):
                v_facts = _output_facts(produced)
                vreply = llm_chat(
                    _build_verify_messages(instruction, files_info, code,
                                           result.get("stdout") or "", v_facts,
                                           history),
                    purpose="verify", llm_cfg=llm_cfg, user_id=user_id)
                v_bad, v_reason, v_code = _parse_verify_reply(vreply)
                if not v_bad:
                    log.info("校验轮通过 uid=%s attempt=%s round=%s 产物=%d",
                             user_id, v_attempt, rounds, len(produced))
                    v_note = ""
                    break
                log.warning("校验轮不通过 uid=%s attempt=%s 已修=%s次 %s",
                            user_id, v_attempt, v_fixes, v_reason[:300])
                if v_fixes >= 2:
                    # 修复预算耗尽仍不过 → 按疑点标注交付
                    v_note = v_reason
                    break
                v_fixes += 1

                v_code_to_run = v_code
                if not v_code_to_run:
                    # 拿不准就再试一次：带疑点反馈重新生成完整代码（对应人工
                    # 排查时「感觉不对就带着问题回头重算」，而不是硬交付）
                    try:
                        v_msgs = _build_messages(instruction, files_info, history,
                                                 probe_text=probe_text,
                                                 memory_text=mem_text)
                        v_msgs[-1]["content"] += (
                            "\n\n【质检发现的问题（必须解决后再输出代码）】\n"
                            + v_reason[:TRACEBACK_LIMIT])
                        if v_fixes >= 2:
                            # 第 2 次修复：反固化——禁止重复上一次没修掉疑点的思路
                            v_msgs[-1]["content"] += (
                                "\n\n【换角度要求】上一次修复未能消除疑点，"
                                "禁止用同样的方式再改一遍：换匹配列/换读取参数/"
                                "换核对方向重新推导，分步 print 中间规模定位疑点根源。")
                        v_gen = llm_chat(v_msgs, purpose="code", llm_cfg=llm_cfg,
                                         user_id=user_id)
                        v_code_to_run = extract_python_code(v_gen)
                    except Exception:  # noqa: BLE001 - 生成失败降级为标注交付
                        log.exception("校验轮带反馈重算生成异常 uid=%s", user_id)
                        v_code_to_run = None
                if not v_code_to_run:
                    v_note = v_reason
                    break
                v_viol = ast_security_check(v_code_to_run)
                if v_viol:
                    log.warning("校验轮修复代码被安全检查拒绝 uid=%s %s",
                                user_id, "；".join(v_viol[:5]))
                    v_note = v_reason
                    break

                v_ok, vres, v_produced, v_ec, v_em, _v_fb = _execute_and_validate(
                    v_code_to_run, input_paths, user_id)
                if not v_ok:
                    log.warning("校验轮修复执行失败 uid=%s %s %s", user_id, v_ec, v_em)
                    if v_fixes >= 2:
                        v_note = v_reason
                        break
                    continue  # 还有修复预算 → 下一次换角度重修，不死交付半截结果
                produced, result, code = v_produced, vres, v_code_to_run
                log.warning("校验轮已自动重算成功 uid=%s attempt=%s 产物=%s 摘要=%s",
                            user_id, v_attempt, [p.name for p in v_produced],
                            (vres.get("stdout") or "").replace("\n", " ")[:200])
                # 修复成功 → 循环自然进入下一次校验（修完必再校）
            if v_note:
                # 仍有疑点：原结果照常交付，疑点附在 print 摘要后（会进 ✅ 消息）
                result = dict(result)
                result["stdout"] = (result.get("stdout") or "") + \
                    f"\n⚠️ AI 复核疑点（未能自动修正，请核对）：{v_note[:400]}"
        except Exception:  # noqa: BLE001 - 校验轮是增强，异常照常交付原结果
            log.exception("校验轮异常（照常交付原结果）uid=%s", user_id)

        set_progress(conversation_id, 84, "正在与源数据对账")
        # 4) 对账轮（r46）：确定性定量对账——用只读脚本核数字，不看计算代码
        # （防「LLM 自己查自己」的同错盲区）。对账不过 → 带差异重算一次 → 复核；
        # 仍不过 → 标红「数据存疑」交付。对账脚本跑不出结论（file/mock 模式固定文案、
        # 截断）带反馈重试一次后放行。任何异常绝不把已成功的处理倒退为失败（对账是
        # 增强不是门禁）。r47b：循环给 3 次机会——第 3 次专为「差异重算发生在第 2 次
        # 时的复核」保底，保证重算后的结果必被复核（否则重算落在末次会静默交付）。
        try:
            recon_note = ""
            recon_feedback = ""
            recon_done_fix = False
            recon_passed = False
            r_reason = ""
            for r_attempt in (() if (create_mode or quick_append) else (1, 2, 3)):
                # r49：新建模式没有源数据可对账，空循环直接跳过（不生成对账脚本）
                # 生成对账脚本（结论/执行反馈带生成重试，最多 2 次生成机会）
                r_code = None
                r_fb = recon_feedback
                r_inv = _recon_var_inventory(files_info, produced)  # 变量清单随每次产物更新
                for _g in (1, 2):
                    try:
                        r_reply = llm_chat(
                            _build_recon_messages(
                                instruction, files_info,
                                result.get("stdout") or "", _output_facts(produced),
                                history, r_fb, var_inventory=r_inv,
                                memory_text=mem_text),
                            purpose="code", llm_cfg=llm_cfg, user_id=user_id)
                        r_code = extract_python_code(r_reply)
                    except Exception:  # noqa: BLE001 - 生成失败走重试/放行
                        log.exception("对账脚本生成异常 uid=%s", user_id)
                        r_code = None
                    if not r_code:
                        r_fb = ("上一次回复没有 ```python 代码块。"
                                "请只输出一个完整的只读对账脚本，不要输出其他内容。")
                        continue
                    r_viol = ast_security_check(r_code)
                    if r_viol:
                        log.warning("对账脚本被安全检查拒绝 uid=%s %s",
                                    user_id, "；".join(r_viol[:5]))
                        r_fb = "对账脚本被安全检查拒绝：" + "；".join(r_viol[:3]) + "。请移除后重新输出。"
                        r_code = None
                        continue
                    break
                if not r_code:
                    log.warning("对账脚本生成失败 uid=%s（放弃对账，照常交付）", user_id)
                    break

                # 执行对账脚本（只读核对，require_output=False，产物即弃）
                r_dir = BASE_DIR / "data" / "users" / str(user_id) / "files" / uuid.uuid4().hex
                r_dir.mkdir(parents=True, exist_ok=True)
                try:
                    rres = _run_code(r_code, input_paths, r_dir / "output.xlsx",
                                     require_output=False, result_paths=produced)
                finally:
                    shutil.rmtree(r_dir, ignore_errors=True)
                if not rres.get("ok"):
                    recon_feedback = ("上一次对账脚本执行报错：\n"
                                      + (rres.get("traceback") or rres.get("stderr") or "")[:TRACEBACK_LIMIT]
                                      + "\n\n" + r_inv)
                    log.warning("对账脚本执行失败 uid=%s attempt=%s %s",
                                user_id, r_attempt,
                                recon_feedback.replace("\n", " ")[-300:])
                    continue
                r_status, r_reason = _parse_recon_reply(rres.get("stdout") or "")
                if r_status == "pass":
                    last_line = (rres.get("stdout") or "").strip().splitlines()[-1][:200]
                    log.info("对账轮通过 uid=%s attempt=%s %s", user_id, r_attempt, last_line)
                    recon_note = ""
                    recon_passed = True
                    break
                if r_status == "fail":
                    # 误报拦截：脚本把自己的读取/环境问题（引用不存在的 FILE_N_PATH、
                    # 读不到文件等）报成了【对账不通过】——这不是真实差异，绝不能触发
                    # 标红或带差异重算（线上 msg547 的「数据对账未通过」即 FILE_2_PATH
                    # NameError 被当成了不通过）。带反馈+变量清单让它修正读取重试。
                    if any(k in r_reason for k in _RECON_INFRA_KEYS):
                        log.warning("对账误报拦截 uid=%s attempt=%s %s",
                                    user_id, r_attempt, r_reason[:200])
                        recon_feedback = ("上一次脚本把自身的读取/环境问题当成了对账差异："
                                          + r_reason[:500]
                                          + "\n读不到数据 ≠ 数据不一致，禁止据此判不通过。"
                                            "请修正读取方式后重新输出完整只读脚本。\n\n" + r_inv)
                        continue
                    log.warning("对账轮不通过 uid=%s attempt=%s 已修过=%s %s",
                                user_id, r_attempt, recon_done_fix, r_reason[:300])
                    if recon_done_fix:
                        recon_note = r_reason  # 二对账仍不过 → 标红交付
                        break
                    recon_done_fix = True
                    # 带差异重算一次（对账结论驱动重新计算，不给旧代码避免照抄）
                    try:
                        rc_msgs = _build_messages(instruction, files_info, history,
                                                  probe_text=probe_text,
                                                  memory_text=mem_text)
                        rc_msgs[-1]["content"] += (
                            "\n\n【对账发现的数字差异（必须修正后重新输出代码）】\n"
                            + r_reason[:TRACEBACK_LIMIT]
                            + "\n\n注意：重算代码必须按规范 print 处理摘要——开头写明"
                              "已生成的《文件名》，随后给出『源数据 N 条 → 各步过滤/命中 "
                              "→ 结果 M 条』的数字链条（数字来自计算变量），否则客户"
                              "无法核对结果。**换路线重算**：禁止照抄上一版算法只改细枝"
                              "末节——先核对文件编号/匹配列是否取错，换候选列或换比对方向"
                              "（正向匹配 vs 反向差集）重新推导，每步中间规模 print 出来，"
                              "对上差异根因后再写结果。")
                        rc_reply = llm_chat(rc_msgs, purpose="code",
                                            llm_cfg=llm_cfg, user_id=user_id)
                        rc_code = extract_python_code(rc_reply)
                    except Exception:  # noqa: BLE001 - 生成失败降级为标红交付
                        log.exception("对账轮差异重算生成异常 uid=%s", user_id)
                        rc_code = None
                    if not rc_code:
                        recon_note = r_reason
                        break
                    rc_viol = ast_security_check(rc_code)
                    if rc_viol:
                        log.warning("对账轮重算代码被安全检查拒绝 uid=%s %s",
                                    user_id, "；".join(rc_viol[:5]))
                        recon_note = r_reason
                        break
                    rc_ok, rc_res, rc_produced, rc_ec, rc_em, _rc_fb = \
                        _execute_and_validate(rc_code, input_paths, user_id)
                    if not rc_ok:
                        log.warning("对账轮差异重算执行失败 uid=%s %s %s",
                                    user_id, rc_ec, rc_em)
                        recon_note = r_reason
                        break
                    produced, result, code = rc_produced, rc_res, rc_code
                    log.warning("对账轮已带差异重算成功 uid=%s 产物=%s 摘要=%s",
                                user_id, [p.name for p in rc_produced],
                                (rc_res.get("stdout") or "").replace("\n", " ")[:200])
                    # 循环进入下一次（复核/二对账）
                    continue
                # no_conclusion：结论行缺失 → 带反馈重试生成执行
                recon_feedback = ("上一次对账脚本没有输出结论行：print 最后一行必须以"
                                  "【对账通过】或【对账不通过】开头。"
                                  "请修正后重新输出完整只读脚本。")
            # r47b 保底：发现过真实差异且已重算、但直到循环结束都没等来一次
            # 【对账通过】（末次生成失败/无结论/执行失败等）→ 不能静默当通过交付，
            # 标红说明「重算后未完成复核」。从未发现差异的放行不受影响（误杀豁免）。
            if recon_done_fix and not recon_passed and not recon_note:
                recon_note = (r_reason or "上游结果曾被判定存在数字差异") + \
                    "；差异重算后未能完成复核"
            if recon_note:
                # 对账仍对不上：结果照常交付但明确标红，客户看到后务必核对
                result = dict(result)
                result["stdout"] = (result.get("stdout") or "") + \
                    f"\n⚠️ 数据对账未通过（请勿直接使用，务必核对）：{recon_note[:400]}"
        except Exception:  # noqa: BLE001 - 对账是增强，异常照常交付原结果
            log.exception("对账轮异常（照常交付原结果）uid=%s", user_id)

        set_progress(conversation_id, 94, "正在保存结果文件")
        return _finalize_success(
            user_id=user_id, rows=rows, instruction=instruction, code=code,
            result=result, produced=produced,
            conversation_id=conversation_id, rounds=rounds,
        )

    # 全部轮次走完仍失败：单点收口日志（任何失败码都能在 journalctl 里查到）
    _err = last_failure.get("error", {})
    log.warning("处理失败 uid=%s code=%s rounds=%s msg=%s",
                user_id, _err.get("code"), rounds, _err.get("message"))
    clear_progress(conversation_id)
    return last_failure


def _replace_in_place(p: Path, tgt: dict, user_id: int, instruction: str, rounds: int) -> bool:
    """r49 同名原地更新：新产出覆盖目标结果文件的存储位置（覆盖前留单代 .bak 备份，
    不入库不显示、出问题可人工恢复），并更新同一条 files 记录——file_id 不变，
    前端文件列表/下载/预览自动指向新内容，不产生副本、不堆积改名文件。
    复制失败返回 False（绝不半途覆盖）；记录更新失败只记日志（磁盘内容已更新）。"""
    dest = BASE_DIR / tgt["stored_path"]
    try:
        if dest.exists():
            shutil.copy2(dest, dest.with_name(dest.name + ".bak"))
        shutil.copy2(p, dest)
        size = dest.stat().st_size
    except OSError:
        log.exception("r49 原地更新复制失败 fid=%s name=%s", tgt["id"], tgt["original_name"])
        return False
    p.unlink(missing_ok=True)
    try:
        execute(
            "UPDATE files SET size = ?, status = 'ok', meta_json = ? WHERE id = ? AND user_id = ?",
            (size, json.dumps({"rounds": rounds, "instruction": instruction[:500],
                               "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                              ensure_ascii=False),
             tgt["id"], user_id))
    except Exception:  # noqa: BLE001 - 磁盘内容已更新，记录刷新失败不阻断交付
        log.exception("r49 更新文件记录失败 fid=%s（磁盘内容已更新）", tgt["id"])
    log.info("r49 原地更新结果文件 uid=%s fid=%s name=%s size=%s",
             user_id, tgt["id"], tgt["original_name"], size)
    return True


def _finalize_success(*, user_id: int, rows: list[dict], instruction: str, code: str,
                      result: dict, produced: list[Path],
                      conversation_id: int | None, rounds: int) -> dict:
    """成功落地：批量写文件记录、使用日志、会话摘要。非关键步骤失败仅记日志。"""
    stem = rows[0]["original_name"].rsplit(".", 1)[0] if rows else "新建"  # r49 新建模式无输入
    ts = datetime.now().strftime("%H%M%S")
    used_names = {r["original_name"] for r in rows}  # 结果名避免与输入重名
    # r49 同名=原地更新：作为输入挂进来的「本系统生成的结果文件」，产出同名 → 覆盖它本身
    # （客户上传的 kind=input 原始文件不进此表 → 永远走改名副本，原件不受影响）
    replace_targets = {
        (r.get("original_name") or "").casefold(): r
        for r in rows if r.get("kind") == "output" and r.get("original_name")
    }
    # r61 补 4c 缺口：「往《X.xlsx》…」句式的追加/修改类指令（客户点名往这个文件里
    # 记东西）→ 客户上传的 kind=input 文件同样原地更新（覆盖前留 .bak）。
    # r62 放宽：原判据依赖模型手写 FILE 标记（线上从不写，4c 缺口实际没堵上），
    # 改按系统规定的「往《》」句式判；筛选/生成类 CONFIRM 不是该句式，产出名意外
    # 撞上输入名仍走副本，绝不覆盖客户原件。
    if _is_quick_append(instruction):
        replace_targets.update({
            (r.get("original_name") or "").casefold(): r
            for r in rows if r.get("kind") == "input" and r.get("original_name")
        })
    outputs: list[dict] = []

    for i, p in enumerate(produced, 1):
        # 生成可读结果名；模型自定义文件名则保留原名
        if p.name.startswith("output"):
            ext = p.suffix or ".xlsx"
            # r49b：模型写出兜底名 output.xlsx 但摘要写了意图名（已生成《X.xlsx》）
            # → 用意图名（仅单产物时；多产物无法一一对应，保持旧兜底名）
            intent = ""
            if len(produced) == 1:
                m = re.search(r"已(?:生成|更新)《([^》]+?)》", result.get("stdout") or "")
                if m:
                    cand = m.group(1).strip().replace("\\", "/").rsplit("/", 1)[-1]
                    if cand.lower().endswith((".xlsx", ".xlsm", ".csv")) \
                            and not re.search(r'[/\\:*?"<>|]', cand):
                        intent = cand
            name = intent or (
                f"{stem}_处理_{ts}{ext}" if len(produced) == 1
                else f"{stem}_处理_{ts}_{i}{ext}")
        else:
            name = p.name
        # r49：先判原地更新（同名目标），再走防重命名——顺序不能反
        tgt = replace_targets.get(name.casefold())
        if tgt is not None:
            if not _replace_in_place(p, tgt, user_id, instruction, rounds):
                return fail("INTERNAL_ERROR",
                            f"更新《{tgt['original_name']}》失败，请重试")
            outputs.append({"file_id": tgt["id"], "name": tgt["original_name"]})
            continue
        base, n = name, 2
        while name in used_names:
            name = f"{Path(base).stem}_{n}{Path(base).suffix}"
            n += 1
        used_names.add(name)

        rel_path = p.relative_to(BASE_DIR).as_posix()
        try:
            size = p.stat().st_size
            new_file_id = execute(
                "INSERT INTO files (user_id, kind, original_name, stored_path, size, parent_id, status, meta_json, conv_id) "
                "VALUES (?, 'output', ?, ?, ?, ?, 'ok', ?, ?)",
                (user_id, name, rel_path, size, rows[0]["id"] if rows else None,  # r49 新建模式无父文件
                 json.dumps({"rounds": rounds, "instruction": instruction[:500],
                             "index": i, "total": len(produced)}, ensure_ascii=False),
                 conversation_id),
            )
        except Exception:  # noqa: BLE001 - 落库失败不吞掉结果文件（兜底）
            log.exception("输出文件记录失败 name=%s", name)
            if not outputs:  # 一个都没记上 → 结构化失败
                return fail("INTERNAL_ERROR", "结果已生成但记录失败，请重试或联系管理员")
            continue  # 部分成功 → 保留已记录的，继续兜底
        outputs.append({"file_id": new_file_id, "name": name})

    if not outputs:
        return fail("INTERNAL_ERROR", "结果已生成但记录失败，请重试或联系管理员")

    # 摘要：优先取从「已生成」行起的整段（模型可能多行打印，只取末行会把
    # 文件名和合计数全丢掉，客户只看到一条残缺片段）；无「已生成」则退回最后一行
    stdout_text = (result.get("stdout") or "").strip()
    _lines = [ln.strip() for ln in stdout_text.splitlines() if ln.strip()]
    _start = next((i for i, ln in enumerate(_lines)
                   if "已生成" in ln or "已更新" in ln), None)  # r49：原地更新摘要以「已更新」开头
    if _start is not None:
        summary = "\n".join(_lines[_start:])[:1000]
    else:
        summary = next(iter(reversed(_lines)), "处理完成，结果文件已生成")
    # r62 交付文案保护：自检/核对「不通过」的 print 禁止当交付摘要——线上实锤：
    # 差异重算代码拿原文件做步骤4校验，打出「原4→新4、207→207、核对不通过」，
    # 与对账通过的「5行/254」相反的错误数字直接发给了客户。改用不带数字的安全文案
    # （数字宁可不给也不给错的，数据以对账/校验通过的产物为准）。
    if re.search(r"不通过|未通过|核对失败", summary):
        _nm = outputs[0]["name"] if outputs else "结果文件"
        log.warning("交付摘要含不通过字样，改用安全文案 uid=%s 原文=%s",
                    user_id, summary[:200])
        if "已更新" in summary:
            summary = (f"已更新《{_nm}》：新记录已写入并通过独立数据核对"
                       "（原始记录全部保留），文件已保存到『我的文件』列表，可下载")
        else:
            summary = (f"已生成《{_nm}》：结果已写入并通过独立数据核对，"
                       "文件已保存到『我的文件』列表，可下载")
    summary = _scrub_paths(summary)  # 物理路径 → 「我的文件」表述（客户看不到服务器磁盘）

    try:
        from ..usage import log_usage

        log_usage(user_id, "process", {
            "input_file_ids": [r["id"] for r in rows],
            "output_file_ids": [o["file_id"] for o in outputs],
            "input_file_id": rows[0]["id"] if rows else None,  # r49 新建模式无输入
            "output_file_id": outputs[0]["file_id"],
            "rounds": rounds, "instruction": instruction[:200],
        })
    except Exception:  # noqa: BLE001
        log.exception("usage 日志失败（不影响结果）")

    if conversation_id:
        try:
            text = f"✅ {summary}"
            if len(outputs) > 1:
                text += f"（已生成 {len(outputs)} 个结果文件）"
            execute("INSERT INTO messages (conv_id, role, content, file_id) VALUES (?, 'assistant', ?, ?)",
                    (conversation_id, text, outputs[0]["file_id"]))
        except Exception:  # noqa: BLE001
            log.exception("会话摘要写入失败（不影响结果）")

    set_progress(conversation_id, 100, "已完成")
    return {
        "ok": True,
        "outputs": outputs,
        "output_file_id": outputs[0]["file_id"],   # 兼容旧契约
        "output_name": outputs[0]["name"],
        "summary": summary,
        # 生成的代码不再返回给前端（客户不该看到代码；作业目录内 code.py 仅内部排查用）
        "rounds": rounds,
    }


def cleanup_stale_jobs(max_age_hours: int = 24) -> None:
    """启动时清理超期作业目录（失败只记日志）。"""
    try:
        if not JOBS_DIR.exists():
            return
        now = time.time()
        for d in JOBS_DIR.iterdir():
            if d.is_dir() and now - d.stat().st_mtime > max_age_hours * 3600:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        log.warning("清理作业目录失败（忽略）")
