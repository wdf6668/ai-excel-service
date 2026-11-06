"""子进程执行器（独立脚本，不 import app 包）。

用法: python runner.py <job_dir>
- 读取 job_dir/code.py，在受限命名空间中执行
- 路径通过环境变量 INPUT_PATH / OUTPUT_PATH 注入，脚本内可用同名全局变量
- 第 1 层防线在 app/services/code_guard.py（AST 检查），这里内置第 2 层：
  受限 __builtins__（危险内置黑名单，与 code_guard.BLOCKED_NAMES 同源；模块白名单 __import__）
- Linux 下追加 resource 限制（CPU/内存），Windows 回退为仅靠父进程超时
- 结果写入 job_dir/result.json: {ok, stdout, stderr, traceback, output_exists}
"""
from __future__ import annotations

import ast as _ast
import io
import json
import os
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

# 与 app/services/code_guard.py 保持一致（本脚本独立运行，不能 import app）
# app=确定性读取器 excel_reader（PYTHONPATH=项目根，app 包 __init__ 为空）
IMPORT_WHITELIST = {
    "pandas", "numpy", "openpyxl", "math", "datetime", "re", "json",
    "statistics", "calendar", "decimal", "itertools", "functools",
    "collections", "copy", "string", "typing", "warnings", "time",
    "app",
}

# 与 app/services/code_guard.py 的 BLOCKED_NAMES 保持一致（本脚本独立运行，不能 import app）。
# 【两层禁用口径必须同步】AST 层是黑名单（只拦危险项），运行时层曾是白名单——
# 两层不一致时，模型合法写法会在运行时 NameError（SystemExit/except FileNotFoundError 都中过招）。
# 故运行时层改为同源黑名单：危险项两层都禁，名单外的正常内置全放开。
DANGEROUS_BUILTINS = {
    "eval", "exec", "compile", "open", "input",
    "globals", "locals", "vars", "setattr", "delattr", "getattr",
    "breakpoint", "exit", "quit", "help", "memoryview",
}  # noqa: F841 - __import__ 不在其中：下面单独换成模块白名单 safe_import


def _apply_rlimits() -> None:
    if sys.platform != "linux":
        return  # Windows 无 resource 模块，超时由父进程负责
    try:
        import resource

        cpu_sec = int(os.environ.get("JOB_CPU_SEC", "90"))
        mem_bytes = int(os.environ.get("JOB_MEM_BYTES", str(4 * 1024 ** 3)))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec + 10))
        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
    except Exception:  # noqa: BLE001 - 限制失败不阻断执行，超时兜底仍在
        pass


def _patch_openpyxl_cell_writes() -> None:
    """openpyxl 写单元格安全垫（r44 事故：Cannot convert <NA> to Excel）。

    客户文件常见 pandas 可空类型列，处理中产生 pd.NA/NaT 后，生成代码
    ws.append()/cell 赋值会直接 ValueError 崩掉整单。此处在 exec 前 patch：
    NAType/NaTType → None（空单元格）；其他 openpyxl 认不出的值 → str 兜底。
    原则：宁可一个格子写得糙，绝不让整个任务失败。patch 失败则失去安全垫，
    不阻断执行（与原行为一致）。
    """
    try:
        from openpyxl.cell.cell import Cell

        if getattr(Cell, "_safe_write_patched", False):
            return
        orig_bind = Cell._bind_value

        def _safe_bind(self, value):
            # 预防式转换：NaT 是 datetime 子类，openpyxl 不报错但会把 NaT 存进单元格
            # （保存 xlsx 时才崩），必须在绑定前就换成空值
            if type(value).__name__ in ("NAType", "NaTType"):
                value = None
            try:
                orig_bind(self, value)
            except (ValueError, TypeError):
                orig_bind(self, str(value))  # 未知类型 → 文本兜底，不许崩

        Cell._bind_value = _safe_bind
        Cell._safe_write_patched = True
    except Exception:  # noqa: BLE001 - patch 失败不阻断执行
        pass


def _build_restricted_builtins() -> dict:
    import builtins as _b

    # 内置全集剔除：①危险项（DANGEROUS_BUILTINS，与 AST 层 BLOCKED_NAMES 同源）
    # ②一切 dunder（AST 层全禁双下划线，仅回加类定义必需的 __build_class__）
    # —— 名单外的正常内置（FileNotFoundError/ImportError/dir/bin/SystemExit…）全部可用，
    # 彻底消除「AST 放行、运行时 NameError」的两层口径不一致
    safe: dict = {}
    for name, value in vars(_b).items():
        if name in DANGEROUS_BUILTINS:
            continue
        if name.startswith("__") and name != "__build_class__":
            continue
        safe[name] = value

    real_import = _b.__import__

    def safe_import(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
        root = str(name).split(".")[0]
        if root in IMPORT_WHITELIST:
            return real_import(name, globals, locals, fromlist, level)
        raise ImportError(f"禁止导入模块：{name}")

    safe["__import__"] = safe_import  # 替换真 __import__：模块白名单仍是硬约束
    safe["__name__"] = "__main__"
    safe["__builtins__"] = safe  # 自引用，符合 CPython 预期
    return safe


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python runner.py <job_dir>", file=sys.stderr)
        sys.exit(2)

    job_dir = Path(sys.argv[1])
    code_path = job_dir / "code.py"
    result_path = job_dir / "result.json"

    result = {
        "ok": False,
        "stdout": "",
        "stderr": "",
        "traceback": "",
        "output_exists": False,
    }

    try:
        code = code_path.read_text(encoding="utf-8")
        # 语法兜底（正常情况下父进程 AST 检查已过）
        try:
            _ast.parse(code)
        except SyntaxError as e:
            result["traceback"] = f"语法错误：{e}"
            result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            return

        input_path = os.environ.get("INPUT_PATH", "")
        output_path = os.environ.get("OUTPUT_PATH", "")
        output_dir = os.environ.get("OUTPUT_DIR", "")

        # 多输入文件：FILE_1_PATH, FILE_2_PATH ...
        file_paths = {k: v for k, v in os.environ.items()
                      if k.startswith("FILE_") and k.endswith("_PATH")}
        # 已生成的结果文件：RESULT_1_PATH, RESULT_2_PATH ...（对账轮核对结果内容用）
        result_paths = {k: v for k, v in os.environ.items()
                        if k.startswith("RESULT_") and k.endswith("_PATH")}

        globals_dict: dict = {
            "__name__": "__main__",
            "__file__": str(code_path),
            "__builtins__": _build_restricted_builtins(),
            "INPUT_PATH": input_path,
            "OUTPUT_PATH": output_path,
            "OUTPUT_DIR": output_dir,
            **file_paths,
            **result_paths,
        }

        _apply_rlimits()
        _patch_openpyxl_cell_writes()

        out_buf, err_buf = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                exec(compile(code, str(code_path), "exec"), globals_dict)  # noqa: S102 - 受限命名空间
            result["ok"] = True
        except SystemExit as e:
            # 生成代码的"友好提示 + raise SystemExit 早退"写法：
            # code 为 None/0 视为正常结束（提示已在 stdout，照常消费）；非 0/非空才是失败
            if e.code in (None, 0):
                result["ok"] = True
            else:
                result["traceback"] = f"代码提前结束（退出码 {e.code}）"
        except BaseException:  # noqa: BLE001 - 需要把生成代码的任何异常写入结果
            result["traceback"] = traceback.format_exc(limit=8)

        result["stdout"] = out_buf.getvalue()[-4000:]
        result["stderr"] = err_buf.getvalue()[-4000:]
        if output_path or output_dir:
            exists = Path(output_path).exists() if output_path else False
            # 多输出：模型可能只往 OUTPUT_DIR 写自定义文件名
            if not exists and output_dir:
                try:
                    exists = any(p.is_file() and p.suffix.lower() in (".xlsx", ".xlsm", ".csv")
                                 for p in Path(output_dir).iterdir())
                except OSError:
                    exists = False
            result["output_exists"] = exists
            # 成功但没产出文件也算失败；数据问答模式（REQUIRE_OUTPUT=0，只 print 不生成文件）除外
            require_output = os.environ.get("REQUIRE_OUTPUT", "1") != "0"
            if require_output and result["ok"] and not exists:
                result["ok"] = False
                result["traceback"] = (result["traceback"] + "\n代码执行完毕但未生成输出文件。").strip()

    except BaseException:  # noqa: BLE001 - runner 自身异常也要写结果，绝不静默
        result["traceback"] = "runner 自身异常：\n" + traceback.format_exc(limit=8)

    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
