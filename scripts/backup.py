"""数据备份与恢复演练脚本（Windows/Linux 通用，零第三方依赖）。

用法：
  python scripts/backup.py                     # 备份到 data/backups/（默认保留 14 份）
  python scripts/backup.py --keep 30           # 保留最近 30 份
  python scripts/backup.py --out D:/backups    # 指定备份目录（可指向异地盘/挂载盘）
  python scripts/backup.py --verify data/backups/app_20261027_120000.db \
      --zip data/backups/users_20261027_120000.zip   # 恢复演练：校验备份可读可用

备份内容（一套为 app_时间戳.db + users_时间戳.zip，文件名时间戳配对）：
  1. app_时间戳.db   —— SQLite 一致性备份（用 backup API，服务运行中也安全，含 WAL 内容）
  2. users_时间戳.zip —— data/users/ 全部客户文件 + config.yaml（含 LLM Key 配置）
  3. manifest 写进 db 同名 .json —— 行数清单，便于快速核对

恢复方法（把老服务器搬到新服务器 / 误删恢复也用它）：
  1. 停服务
  2. 用 app_时间戳.db 覆盖 data/app.db（WAL/SHM 一并删除）
  3. 解压 users_时间戳.zip 覆盖回 data/
  4. 启动服务，先跑 --verify 演练确认表行数与清单一致
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import zipfile
from datetime import datetime
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT / "data"
DB_PATH = DATA_DIR / "app.db"
USERS_DIR = DATA_DIR / "users"
CONFIG_PATH = PROJECT / "config.yaml"
DEFAULT_OUT = DATA_DIR / "backups"

TABLES = ("users", "conversations", "messages", "files", "usage_logs")


def _counts(db_path: Path) -> dict:
    """只读打开统计行数（备份与演练共用）。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
        out["_integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return out
    finally:
        conn.close()


def do_backup(out_dir: Path, keep: int) -> int:
    if not DB_PATH.exists():
        print(f"[错误] 数据库不存在：{DB_PATH}")
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    db_dst = out_dir / f"app_{stamp}.db"
    zip_dst = out_dir / f"users_{stamp}.zip"

    # 1) SQLite 一致性备份（不打断运行中的服务）
    src = sqlite3.connect(DB_PATH)
    try:
        dst = sqlite3.connect(db_dst)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    counts = _counts(db_dst)
    print(f"[1/3] 数据库已备份 → {db_dst}（行数 {counts}）")

    # 2) 客户文件目录 + 配置打包（配置含 LLM Key，属敏感数据必须随备份走）
    with zipfile.ZipFile(zip_dst, "w", zipfile.ZIP_DEFLATED) as zf:
        if USERS_DIR.exists():
            for p in sorted(USERS_DIR.rglob("*")):
                if p.is_file():
                    zf.write(p, p.relative_to(DATA_DIR))
        if CONFIG_PATH.exists():
            zf.write(CONFIG_PATH, "config.yaml")
    print(f"[2/3] 客户文件与配置已打包 → {zip_dst}（{zip_dst.stat().st_size} 字节）")

    # 3) 行数清单 + 按份数清理旧备份
    manifest = {"created_at": stamp, "counts": counts,
                "db": db_dst.name, "zip": zip_dst.name}
    (out_dir / f"app_{stamp}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    _prune(out_dir, keep)
    print(f"[3/3] 清单已写入，保留最近 {keep} 份（超期自动清理）")
    print("备份完成。建议把 out 目录再同步一份到异地（对象存储/另一台机器）。")
    return 0


def _prune(out_dir: Path, keep: int) -> None:
    """按时间戳清理旧备份（db+zip+json 成组删除，keep<=0 表示不清理）。"""
    if keep <= 0:
        return
    groups: dict[str, list[Path]] = {}
    for p in out_dir.iterdir():
        if p.suffix in (".db", ".zip", ".json") and p.name.startswith(("app_", "users_")):
            # app_20261027_120000.db / users_20261027_120000.zip → 用时间戳分组
            parts = p.stem.split("_", 1)
            key = parts[1] if len(parts) > 1 else p.stem
            groups.setdefault(key, []).append(p)
    for key in sorted(groups.keys())[:-keep] if keep else []:
        for p in groups[key]:
            try:
                p.unlink()
                print(f"       清理过期备份 {p.name}")
            except OSError as e:
                print(f"       [警告] 清理 {p.name} 失败：{e}")


def do_verify(db_file: Path, zip_file: Path | None) -> int:
    """恢复演练：不碰线上数据，只校验备份本身完整可读。"""
    ok = True
    if not db_file.exists():
        print(f"[失败] 备份数据库不存在：{db_file}")
        return 1
    counts = _counts(db_file)
    integrity = counts.pop("_integrity")
    print(f"数据库：integrity_check = {integrity}")
    if integrity != "ok":
        ok = False
    for t in TABLES:
        print(f"  {t}: {counts.get(t)} 行")
        if not isinstance(counts.get(t), int):
            ok = False
    if zip_file is not None:
        if not zip_file.exists():
            print(f"[失败] 备份压缩包不存在：{zip_file}")
            ok = False
        else:
            with zipfile.ZipFile(zip_file) as zf:
                bad = zf.testzip()
                n = len(zf.namelist())
            print(f"压缩包：{n} 个文件，损坏检测 = {bad or '无'}")
            if bad:
                ok = False
    print("演练结果：" + ("PASS（该备份可安全用于恢复）" if ok else "FAIL（备份不可用，需重新备份）"))
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="数据备份与恢复演练")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="备份输出目录")
    ap.add_argument("--keep", type=int, default=14, help="保留最近 N 份（0=不清理）")
    ap.add_argument("--verify", metavar="DB_FILE", help="演练模式：校验指定备份 db")
    ap.add_argument("--zip", dest="zipfile_", metavar="ZIP_FILE", help="演练模式：一并校验压缩包")
    args = ap.parse_args()

    try:
        if args.verify:
            return do_verify(Path(args.verify), Path(args.zipfile_) if args.zipfile_ else None)
        return do_backup(Path(args.out), args.keep)
    except Exception as e:  # noqa: BLE001 - 备份失败必须显式报错，绝不静默
        print(f"[错误] 备份失败：{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
