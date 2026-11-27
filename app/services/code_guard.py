"""生成代码的 AST 静态安全检查（第 1 层防线，配合子进程受限 builtins 使用）。

定性：防误用而非防攻击（付费半信任客户）。返回违规列表，空列表 = 通过。
"""
from __future__ import annotations

import ast

# 允许 import 的模块白名单（数值计算 + 文件处理所需；app=确定性读取器
# from app.services.excel_reader import read_excel，app 包 __init__ 为空无副作用）
IMPORT_WHITELIST = {
    "pandas", "numpy", "openpyxl", "math", "datetime", "re", "json",
    "statistics", "calendar", "decimal", "itertools", "functools",
    "collections", "copy", "string", "typing", "warnings", "time",
    # random 纯计算、无 I/O，模型常拿它做抽样/打散；放进白名单避免整单被拒重试
    "random",
    "app",
}

# 绝对禁止的名称调用（【同步】app/worker/runner.py 的 DANGEROUS_BUILTINS 与此同源，
# 两层口径不一致会让模型合法写法在运行时 NameError）
BLOCKED_NAMES = {
    "eval", "exec", "compile", "__import__", "open", "input",
    "globals", "locals", "vars", "setattr", "delattr", "getattr",
    "breakpoint", "exit", "quit", "help", "memoryview",
}

BLOCKED_MODULES = {
    "os", "sys", "subprocess", "shutil", "socket", "ssl", "http", "urllib",
    "requests", "httpx", "pathlib", "ctypes", "importlib", "threading",
    "multiprocessing", "pickle", "shelve", "sqlite3", "webbrowser",
}


def ast_security_check(code: str) -> list[str]:
    violations: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"代码语法错误：{e}"]

    for node in ast.walk(tree):
        # 1) 禁止一切 dunder 属性/名称访问（堵死经典对象图逃逸链）
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            violations.append(f"禁止访问双下划线属性：{node.attr}")
        if isinstance(node, ast.Name) and node.id.startswith("__") and node.id.endswith("__"):
            violations.append(f"禁止使用双下划线名称：{node.id}")

        # 2) import 白名单
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in IMPORT_WHITELIST:
                    violations.append(f"禁止导入模块：{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in IMPORT_WHITELIST:
                violations.append(f"禁止导入模块：{node.module}")

        # 3) 危险名称调用
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in BLOCKED_NAMES:
                    violations.append(f"禁止调用：{func.id}()")
            elif isinstance(func, ast.Attribute) and func.attr in ("eval", "exec", "system", "popen"):
                violations.append(f"禁止调用：.{func.attr}()")

        # 4) 危险名称引用（含 from-import 的绑定）
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in BLOCKED_NAMES:
            violations.append(f"禁止使用：{node.id}")

    # 去重保持顺序
    seen: set[str] = set()
    unique = []
    for v in violations:
        if v not in seen:
            seen.add(v)
            unique.append(v)
    return unique


# 允许子进程内使用的内置函数子集（第 2 层防线，AST 被绕过时兜底）
SAFE_BUILTINS = [
    "abs", "all", "any", "bool", "bytearray", "bytes", "callable", "chr",
    "classmethod", "complex", "dict", "divmod", "enumerate", "filter", "float",
    "format", "frozenset", "hasattr", "hash", "hex", "id", "int", "isinstance",
    "issubclass", "iter", "len", "list", "map", "max", "min", "next", "object",
    "oct", "ord", "pow", "print", "property", "range", "repr", "reversed",
    "round", "set", "slice", "sorted", "staticmethod", "str", "sum", "super",
    "tuple", "type", "zip", "True", "False", "None", "Exception", "ValueError",
    "TypeError", "KeyError", "IndexError", "ZeroDivisionError", "ArithmeticError",
    "RuntimeError", "StopIteration", "AttributeError", "NameError", "OSError",
    "OverflowError", "AssertionError", "LookupError", "NotImplementedError",
    "DeprecationWarning", "UserWarning", "Warning",
]
