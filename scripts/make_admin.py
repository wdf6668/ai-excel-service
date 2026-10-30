"""把某个已注册用户设为管理员（或撤销管理员）。

用法：
  python scripts/make_admin.py uitab27          # 设为管理员并启用
  python scripts/make_admin.py uitab27 --demote # 撤销管理员（保留普通用户）
  python scripts/make_admin.py uitab27 --enable # 仅解除停用

说明：新库第一个注册账号会自动成为管理员；老库升级后用本脚本指定首个管理员。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import execute, query_one  # noqa: E402


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args:
        print(__doc__)
        return 1
    username = args[0]

    row = query_one("SELECT id, role, disabled FROM users WHERE username = ?", (username,))
    if row is None:
        print(f"[错误] 用户不存在：{username}")
        return 1

    if "--demote" in flags:
        others = query_one(
            "SELECT COUNT(*) AS n FROM users WHERE role='admin' AND disabled=0 AND id != ?",
            (row["id"],))
        if (row["role"] == "admin" and not row["disabled"]) and others["n"] == 0:
            print("[错误] 这是最后一个启用的管理员，先指定别人为管理员再撤销")
            return 1
        execute("UPDATE users SET role='user' WHERE id=?", (row["id"],))
        print(f"已撤销 {username} 的管理员权限")
        return 0

    execute("UPDATE users SET role='admin', disabled=0 WHERE id=?", (row["id"],))
    print(f"{username} 已设为 admin，并解除停用状态")
    return 0


if __name__ == "__main__":
    sys.exit(main())
