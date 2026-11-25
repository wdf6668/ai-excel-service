"""管理后台 API（仅 role=admin 可用）：用户列表（含用量）、停用/启用、重置密码、改角色、
AI 开通（统一API/单独API）、删除账号（可选连数据删）、统一 API 配置、数据备份（整站/客户数据）。

保护规则（绝不允许把服务锁死）：
- 不能停用自己、不能把自己降级、不能删除自己；
- 全系统必须至少保留 1 个启用状态的管理员（最后一个管理员不能被停用/降级/删除）；
- protected=1 的受保护账号（gggige）：任何管理员都不能对其停用/删除/重置密码/降级/改AI开通。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from ..auth import current_admin, get_register_settings, hash_password
from ..config import BASE_DIR
from ..db import (delete_parent_keep_orphans, execute, get_setting, query_all,
                  query_one, set_setting)
from ..helpers import fail, ok

router = APIRouter(prefix="/api/admin", tags=["admin"])

LLM_MODES = ("none", "global", "custom")  # AI 开通三态：未开通 / 统一API / 单独API
LLM_KEYS = ("api_base_url", "model_name", "api_key")  # 可配置字段（mode/超时等仍走 config.yaml）

BACKUP_DIR = BASE_DIR / "data" / "backups"
BACKUP_KEEP = 14           # 同类型备份各保留最近 N 份（与 scripts/backup.py 口径一致）
BACKUP_PREFIXES = ("site_", "data_", "app_", "users_")  # 允许访问的备份文件前缀
_MANIFEST_TABLES = ("users", "conversations", "messages", "files", "usage_logs")


def _active_admin_count(exclude_id: int) -> int:
    row = query_one(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
        (exclude_id,))
    return int(row["n"]) if row else 0


def _protected_guard(user_id: int):
    """受保护账号守卫：命中返回 422 结构化错误，否则返回 None（调用方直接 return）。"""
    row = query_one("SELECT protected FROM users WHERE id = ?", (user_id,))
    if row and row["protected"]:
        return fail("PROTECTED_ACCOUNT",
                    "该账号是受保护账号，不能被停用、删除、重置密码或调整角色",
                    status=422)
    return None


@router.get("/users")
def list_users(admin: dict = Depends(current_admin)):
    """用户列表 + 每人的用量汇总（会话数/消息数/文件数/最后活动）。"""
    users = query_all(
        "SELECT id, username, role, disabled, created_at, llm_mode, llm_config, protected, "
        "tokens_used, token_limit "
        "FROM users ORDER BY id")
    convs = query_all("SELECT user_id, COUNT(*) AS n FROM conversations GROUP BY user_id")
    msgs = query_all(
        "SELECT c.user_id AS user_id, COUNT(m.id) AS n FROM messages m "
        "JOIN conversations c ON c.id = m.conv_id GROUP BY c.user_id")
    files = query_all("SELECT user_id, COUNT(*) AS n FROM files GROUP BY user_id")
    active = query_all(
        "SELECT user_id, MAX(created_at) AS last_at FROM usage_logs GROUP BY user_id")
    def _m(rows, uid):
        for r in rows:
            if r["user_id"] == uid:
                return r
        return None
    def _n(rows, uid):
        r = _m(rows, uid)
        return int(r["n"]) if r else 0
    out = []
    for u in users:
        a = _m(active, u["id"])
        try:
            own = json.loads(u["llm_config"] or "{}") or {}
        except ValueError:
            own = {}
        out.append({
            "id": u["id"], "username": u["username"],
            "role": u["role"] or "user", "disabled": bool(u["disabled"]),
            "protected": bool(u["protected"]),
            "tokens_used": int(u["tokens_used"]),
            "token_limit": int(u["token_limit"]),
            "created_at": u["created_at"],
            "llm_mode": u["llm_mode"] or "none",
            "custom_set": bool(str(own.get("api_key", "")).strip()),
            # 单独 API 现有配置回显（管理员维护用；仅管理员端点可见）
            "custom_cfg": {
                "api_base_url": str(own.get("api_base_url", "") or ""),
                "model_name": str(own.get("model_name", "") or ""),
                "api_key": str(own.get("api_key", "") or ""),
            },
            "conversations": _n(convs, u["id"]),
            "messages": _n(msgs, u["id"]),
            "files": _n(files, u["id"]),
            "last_active": a["last_at"] if a else None,
        })
    return ok({"users": out, "admin_id": admin["id"]})


@router.post("/users/{user_id}/disable")
def set_disabled(user_id: int, payload: dict, admin: dict = Depends(current_admin)):
    """停用/启用账号。停用后该账号立即无法登录、已有 Cookie 也失效。"""
    target = query_one("SELECT id, username, role, disabled FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied
    disabled = bool(payload.get("disabled"))
    if user_id == admin["id"] and disabled:
        return fail("VALIDATION_ERROR", "不能停用自己的账号")
    if disabled and (target["role"] or "user") == "admin" and not target["disabled"]:
        if _active_admin_count(user_id) == 0:
            return fail("LAST_ADMIN", "系统至少要保留一个启用的管理员")
    execute("UPDATE users SET disabled = ? WHERE id = ?", (1 if disabled else 0, user_id))
    return ok({"id": user_id, "disabled": disabled})


@router.post("/users/{user_id}/password")
def reset_password(user_id: int, payload: dict, admin: dict = Depends(current_admin)):
    """管理员重置密码（给忘记密码的客户开通用）。"""
    password = str(payload.get("password", ""))
    if len(password) < 6:
        return fail("VALIDATION_ERROR", "密码至少 6 位", status=422)
    target = query_one("SELECT id FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied
    execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), user_id))
    return ok({"id": user_id})


@router.post("/users/{user_id}/role")
def set_role(user_id: int, payload: dict, admin: dict = Depends(current_admin)):
    """设置角色 user / admin。不能把自己降级（防止误操作失去管理入口）。"""
    role = str(payload.get("role", ""))
    if role not in ("user", "admin"):
        return fail("VALIDATION_ERROR", "角色只能是 user 或 admin", status=422)
    if user_id == admin["id"] and role != "admin":
        return fail("VALIDATION_ERROR", "不能撤销自己的管理员权限")
    target = query_one("SELECT id, role FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied
    if (target["role"] or "user") == "admin" and role == "user" and _active_admin_count(user_id) == 0:
        return fail("LAST_ADMIN", "系统至少要保留一个启用的管理员")
    execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return ok({"id": user_id, "role": role})


# ---------- 统一 API 配置（settings 表，可覆盖 config.yaml） ----------

def _mask(key: str) -> str:
    """Key 掩码回显：只露最后 4 位，防截图/旁观泄露。"""
    if not key:
        return ""
    return "****" + key[-4:] if len(key) > 4 else "****"


@router.get("/llm")
def get_llm_settings(admin: dict = Depends(current_admin)):
    """读统一 API 配置。source=settings 表示后台配过，config_file 表示只读 config.yaml。"""
    from ..config import get_config

    raw = get_setting("llm_global", "")
    cfg: dict = {}
    if raw:
        try:
            cfg = {k: str(v) for k, v in (json.loads(raw) or {}).items() if k in LLM_KEYS}
        except ValueError:
            cfg = {}
    base = get_config().llm
    merged = {
        "api_base_url": cfg.get("api_base_url") or base.api_base_url,
        "model_name": cfg.get("model_name") or base.model_name,
        "api_key": cfg.get("api_key") or base.api_key,
    }
    return ok({
        "source": "settings" if cfg else "config_file",
        "mode": base.mode,
        "configured": bool(merged["api_base_url"] and merged["model_name"] and merged["api_key"]),
        "config": {
            "api_base_url": merged["api_base_url"],
            "model_name": merged["model_name"],
            "api_key_masked": _mask(merged["api_key"]),
            "api_key_set": bool(merged["api_key"]),
            # 明文回传供「眼睛」显示（仅管理员端点；掩码字段保留兼容）
            "api_key": merged["api_key"],
        },
    })


@router.put("/llm")
def put_llm_settings(payload: dict, admin: dict = Depends(current_admin)):
    """保存统一 API 配置（覆盖 config.yaml；不传 key 字段则保留原 key）。"""
    cur_raw = get_setting("llm_global", "")
    try:
        cur = json.loads(cur_raw or "{}") or {}
    except ValueError:
        cur = {}
    new = dict(cur)
    for k in ("api_base_url", "model_name"):
        if k in payload:  # 显式传空串 = 清空
            new[k] = str(payload.get(k) or "").strip()
    if "api_key" in payload:
        v = str(payload.get("api_key") or "").strip()
        if v and not v.startswith("****"):  # 掩码回传 = 不改
            new["api_key"] = v
        elif not v:  # 显式清空
            new.pop("api_key", None)
    # 至少填齐三件套才算配置成功（半成品不落库，避免"保存了却用不了"）
    filled = {k: str(new.get(k, "")).strip() for k in LLM_KEYS}
    if all(filled.values()):
        set_setting("llm_global", json.dumps(filled, ensure_ascii=False))
        return ok({"configured": True})
    set_setting("llm_global", json.dumps(
        {k: v for k, v in filled.items() if v}, ensure_ascii=False))
    return ok({"configured": False, "note": "API 地址 / 模型名 / Key 三者都填写后才生效"})


# ---------- 注册设置（要不要邀请码） ----------

@router.get("/register")
def get_register(admin: dict = Depends(current_admin)):
    """注册收口设置：mode + 邀请码（仅管理员可见邀请码本身；注册页只见 mode）。"""
    return ok(get_register_settings())


@router.put("/register")
def put_register(payload: dict, admin: dict = Depends(current_admin)):
    """保存注册设置：register_mode=open|invite|closed；invite 模式邀请码必填。

    写 settings 表（register_settings）覆盖 config.yaml，保存后立即生效，无需重启。
    """
    mode = str(payload.get("register_mode", "")).strip()
    if mode not in ("open", "invite", "closed"):
        return fail("VALIDATION_ERROR", "注册方式只能是 open/invite/closed", status=422)
    code = str(payload.get("invite_code", "")).strip()
    if mode == "invite" and not code:
        return fail("VALIDATION_ERROR", "启用邀请码注册时必须填写邀请码", status=422)
    set_setting("register_settings", json.dumps(
        {"register_mode": mode, "invite_code": code}, ensure_ascii=False))
    return ok({"register_mode": mode, "invite_code": code, "source": "settings"})


# ---------- 按客户 AI 开通 ----------

@router.post("/users/{user_id}/llm")
def set_user_llm(user_id: int, payload: dict, admin: dict = Depends(current_admin)):
    """设置客户 AI 开通：mode=none|global|custom；custom 需带 config{api_base_url,model_name,api_key}。"""
    mode = str(payload.get("mode", ""))
    if mode not in LLM_MODES:
        return fail("VALIDATION_ERROR", "开通状态只能是 none/global/custom", status=422)
    target = query_one("SELECT id, llm_config FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied

    new_cfg = target["llm_config"] or ""
    if mode == "custom":
        raw_cfg = payload.get("config") or {}
        if not isinstance(raw_cfg, dict):
            return fail("VALIDATION_ERROR", "config 必须是对象", status=422)
        # 合并保留未改字段（前端可能只回传 key）
        try:
            old = json.loads(target["llm_config"] or "{}") or {}
        except ValueError:
            old = {}
        merged = {k: str(raw_cfg.get(k, old.get(k, "")) or "").strip() for k in LLM_KEYS}
        if not merged["api_key"]:
            return fail("VALIDATION_ERROR", "单独 API 必须填写 api_key 才算开通", status=422)
        new_cfg = json.dumps({k: v for k, v in merged.items() if v}, ensure_ascii=False)
    elif mode == "global":
        # 切回统一 API 时保留 custom 配置（来回切换不丢），仅生效状态变化
        pass
    execute("UPDATE users SET llm_mode = ?, llm_config = ? WHERE id = ?",
            (mode, new_cfg, user_id))
    return ok({"id": user_id, "llm_mode": mode})


# ---------- TOKEN 用量与限额（管理单独/统一 API 客户的消耗，用满自动停） ----------

@router.post("/users/{user_id}/tokens")
def set_user_tokens(user_id: int, payload: dict, admin: dict = Depends(current_admin)):
    """设置 TOKEN 限额（limit，0=不限）与重置用量计数（reset_used=true）。"""
    target = query_one("SELECT id FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied
    if "limit" in payload:
        try:
            limit = int(payload.get("limit") or 0)
        except (TypeError, ValueError):
            return fail("VALIDATION_ERROR", "限额必须是整数", status=422)
        if limit < 0:
            return fail("VALIDATION_ERROR", "限额不能是负数", status=422)
        execute("UPDATE users SET token_limit = ? WHERE id = ?", (limit, user_id))
    if payload.get("reset_used"):
        execute("UPDATE users SET tokens_used = 0 WHERE id = ?", (user_id,))
    row = query_one("SELECT tokens_used, token_limit FROM users WHERE id = ?", (user_id,))
    return ok({"id": user_id, "tokens_used": int(row["tokens_used"]),
               "token_limit": int(row["token_limit"])})


# ---------- 删除账号（可选连数据删） ----------

def _purge_user_data(user_id: int) -> None:
    """物理删除该用户的全部业务数据：消息→会话→文件(库+磁盘)→目录→使用记录。
    任何单条失败只记录日志继续（宁可少删不可中断报 500）。"""
    conv_ids = [r["id"] for r in query_all(
        "SELECT id FROM conversations WHERE user_id = ?", (user_id,))]
    for i in range(0, len(conv_ids), 200):  # 分块删，避免 SQLite 变量上限
        chunk = conv_ids[i:i + 200]
        execute(f"DELETE FROM messages WHERE conv_id IN ({','.join('?' * len(chunk))})",
                tuple(chunk))
    execute("DELETE FROM conversations WHERE user_id = ?", (user_id,))
    files = query_all("SELECT stored_path FROM files WHERE user_id = ?", (user_id,))
    for f in files:
        p = BASE_DIR / f["stored_path"]
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass  # 磁盘删不掉不阻断库清理（目录级 rmtree 还会再兜一次）
    execute("DELETE FROM files WHERE user_id = ?", (user_id,))
    user_dir = BASE_DIR / "data" / "users" / str(user_id)
    if user_dir.exists():
        shutil.rmtree(user_dir, ignore_errors=True)
    execute("DELETE FROM usage_logs WHERE user_id = ?", (user_id,))


@router.post("/users/{user_id}/delete")
def delete_user(user_id: int, payload: dict | None = None, admin: dict = Depends(current_admin)):
    """删除账号。purge=true 连客户数据（会话/消息/文件/使用记录）一起物理删除；
    purge=false 只删账号，数据孤儿保留（文件不再可下载，但服务器留底）。"""
    purge = bool((payload or {}).get("purge"))
    target = query_one("SELECT id, role, disabled FROM users WHERE id = ?", (user_id,))
    if target is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    denied = _protected_guard(user_id)
    if denied:
        return denied
    if user_id == admin["id"]:
        return fail("VALIDATION_ERROR", "不能删除自己的账号", status=422)
    if (target["role"] or "user") == "admin" and not target["disabled"] \
            and _active_admin_count(user_id) == 0:
        return fail("LAST_ADMIN", "系统至少要保留一个启用的管理员", status=422)

    if purge:
        _purge_user_data(user_id)
        execute("DELETE FROM users WHERE id = ?", (user_id,))
    else:
        # 保留数据（孤儿）：外键 ON 时父行被引用删不掉 → 专用连接关 FK 删
        delete_parent_keep_orphans("DELETE FROM users WHERE id = ?", (user_id,))
    # 其他在线会话的 Cookie：删库后 current_user 查不到用户 → 自然 401，无需额外处理
    return ok({"id": user_id, "purged": purge})


# ---------- 数据备份（整站迁移包 / 客户数据包） ----------

def _backup_counts(db_file: Path) -> dict:
    """只读打开备份库统计行数 + 完整性（写进 manifest 供核对）。"""
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        out = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
               for t in _MANIFEST_TABLES}
        out["_integrity"] = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return out
    finally:
        conn.close()


def _zip_dir_tree(zf: zipfile.ZipFile, root: Path, arc_prefix: str) -> None:
    """把 root 目录下所有文件按原结构打进 zip（arc_prefix 为包内路径前缀）。"""
    if not root.exists():
        return
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            zf.write(p, f"{arc_prefix}/{rel}")


def _zip_whole_site(zf: zipfile.ZipFile, tmp_db: Path) -> None:
    """整站打包：全部代码与配置 + 一致性数据库 + 客户文件 + secret_key。
    排除：备份目录（防自包含递归）、临时任务、缓存、日志、WAL 旁路文件、
    虚拟环境（.venv/venv 是本机绝对路径的死文件，恢复时靠 pip install -r 重建，
    混进包会在解压覆盖时顶掉新机器上能用的 venv 导致服务起不来）。"""
    skip_parts = {"__pycache__", ".git", "logs", ".venv", "venv"}
    for p in sorted(BASE_DIR.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(BASE_DIR)
        rs = rel.as_posix()
        if any(part in skip_parts for part in rel.parts):
            continue
        if p.suffix in (".pyc", ".pyo"):
            continue
        if rs == "data/app.db" or rs.startswith("data/app.db-"):
            continue  # 数据库用下面的一致性备份替代（WAL 内容不散落）
        if rs.startswith(("data/backups/", "data/jobs/")):
            continue  # 备份不打包备份；临时任务目录不迁移
        zf.write(p, rs)
    zf.write(tmp_db, "data/app.db")  # 一致性备份（运行中也安全，含 WAL 已提交内容）


def _make_backup(scope: str) -> tuple[str, dict]:
    """生成备份 zip（scope: site=整站迁移 / data=客户数据），返回 (文件名, manifest)。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = "site" if scope == "site" else "data"
    name = f"{prefix}_{stamp}.zip"

    # 1) SQLite 一致性备份到临时文件（不打断运行中的服务）
    db_src = BASE_DIR / "data" / "app.db"
    if not db_src.exists():
        raise FileNotFoundError(f"数据库不存在：{db_src}")
    tmp_db = BACKUP_DIR / f".tmp_{stamp}.db"
    src = sqlite3.connect(db_src)
    try:
        dst = sqlite3.connect(tmp_db)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    try:
        counts = _backup_counts(tmp_db)
        manifest = {
            "created_at": stamp,
            "scope": scope,
            "counts": counts,
            "restore": (
                "整站迁移：新服务器解压覆盖项目目录 → pip install -r requirements.txt → 启动服务"
                if scope == "site" else
                "客户数据：停服务后用包内 data/app.db 覆盖 data/app.db（删 -wal/-shm），"
                "data/users/ 覆盖回 data/users/ → 启动服务"
            ),
        }
        with zipfile.ZipFile(BACKUP_DIR / name, "w", zipfile.ZIP_DEFLATED) as zf:
            if scope == "site":
                _zip_whole_site(zf, tmp_db)
            else:
                zf.write(tmp_db, "data/app.db")
                _zip_dir_tree(zf, BASE_DIR / "data" / "users", "data/users")
            zf.writestr("backup_manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2))
    finally:
        # 临时库主文件与 WAL/SHM 旁路文件一并删除（WAL 模式下 close 后可能残留）
        for suf in ("", "-wal", "-shm"):
            (BACKUP_DIR / f".tmp_{stamp}.db{suf}").unlink(missing_ok=True)

    _prune_backups(prefix)
    return name, manifest


def _prune_backups(prefix: str) -> None:
    """同类型备份保留最近 BACKUP_KEEP 份，超期按时间戳（文件名）清理。"""
    files = sorted(BACKUP_DIR.glob(f"{prefix}_*.zip"), key=lambda p: p.name)
    for p in files[:-BACKUP_KEEP] if BACKUP_KEEP else []:
        try:
            p.unlink()
        except OSError:
            pass  # 清理失败不影响本次备份结果


@router.post("/backup")
def create_backup(payload: dict, admin: dict = Depends(current_admin)):
    """创建备份。scope=site 整站迁移包（代码+配置+库+客户文件，可部署到别的服务器）；
    scope=data 客户数据包（只含聊天记录数据库 + 客户上传/输出文件，不含代码与配置）。"""
    scope = str(payload.get("scope") or "")
    if scope not in ("site", "data"):
        return fail("VALIDATION_ERROR", "scope 仅支持 site（整站）或 data（客户数据）", status=422)
    try:
        name, manifest = _make_backup(scope)
    except Exception as e:  # noqa: BLE001 - 备份失败必须结构化报错，绝不产生 500
        return fail("BACKUP_FAILED", f"备份失败：{e}")
    size = (BACKUP_DIR / name).stat().st_size
    return ok({"name": name, "scope": scope, "size": size,
               "counts": manifest["counts"], "restore": manifest["restore"]})


@router.get("/backups")
def list_backups(admin: dict = Depends(current_admin)):
    """列出备份文件（含 scripts/backup.py 生成的旧版），新→旧。"""
    items = []
    if BACKUP_DIR.exists():
        kind_map = {"site_": "整站", "data_": "客户数据",
                    "app_": "旧版·数据库", "users_": "旧版·客户文件"}
        for p in BACKUP_DIR.iterdir():
            if not p.is_file() or p.suffix not in (".zip", ".db"):
                continue
            prefix = next((k for k in kind_map if p.name.startswith(k)), None)
            if prefix is None or p.name.startswith(".tmp_"):
                continue
            items.append({
                "name": p.name,
                "kind": kind_map[prefix],
                "size": p.stat().st_size,
                "mtime": datetime.fromtimestamp(p.stat().st_mtime)
                            .strftime("%Y-%m-%d %H:%M:%S"),
            })
    items.sort(key=lambda x: x["name"], reverse=True)
    return ok({"backups": items})


@router.get("/backup/download")
def download_backup(name: str, admin: dict = Depends(current_admin)):
    """下载备份文件。文件名严格校验：禁止路径穿越，只允许备份目录内的已知前缀文件。"""
    if name != Path(name).name or not name.startswith(BACKUP_PREFIXES) \
            or Path(name).suffix not in (".zip", ".db"):
        return fail("NOT_FOUND", "备份文件不存在", status=404)
    path = BACKUP_DIR / name
    if not path.is_file():
        return fail("NOT_FOUND", "备份文件不存在", status=404)
    media = "application/zip" if path.suffix == ".zip" else "application/octet-stream"
    return FileResponse(path, media_type=media, filename=name)


# ---------- 客户使用记录（管理员查看：聊天内容 + 上传/产出文件，只读） ----------

@router.get("/users/{uid}/activity")
def user_activity(uid: int, admin: dict = Depends(current_admin)):
    """某客户的完整使用记录：概览 + 会话列表（消息数/最后时间）+ 文件列表。"""
    u = query_one("SELECT id, username, role, disabled, llm_mode, tokens_used, created_at "
                  "FROM users WHERE id = ?", (uid,))
    if u is None:
        return fail("NOT_FOUND", "用户不存在", status=404)
    convs = query_all(
        "SELECT c.id, c.title, c.created_at, c.closed, count(m.id) AS msgs, "
        "max(m.created_at) AS last_msg FROM conversations c "
        "LEFT JOIN messages m ON m.conv_id = c.id WHERE c.user_id = ? "
        "GROUP BY c.id ORDER BY c.id DESC", (uid,))
    files = query_all(
        "SELECT id, kind, original_name, size, created_at, conv_id FROM files "
        "WHERE user_id = ? ORDER BY id DESC", (uid,))
    tot = query_one(
        "SELECT count(*) AS msgs, max(m.created_at) AS last_msg FROM messages m "
        "JOIN conversations c ON m.conv_id = c.id WHERE c.user_id = ?", (uid,))
    return ok({
        "user": dict(u),
        "conversations": [dict(r) for r in convs],
        "files": [dict(r) for r in files],
        "total": {"messages": (tot["msgs"] if tot else 0),
                  "last_msg": (tot["last_msg"] if tot else None)},
    })


@router.get("/conversations/{cid}/messages")
def conversation_messages(cid: int, admin: dict = Depends(current_admin)):
    """某会话的全部聊天内容（只读）。"""
    conv = query_one("SELECT c.id, c.user_id, c.title, u.username FROM conversations c "
                     "LEFT JOIN users u ON u.id = c.user_id WHERE c.id = ?", (cid,))
    if conv is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    msgs = query_all("SELECT id, role, content, created_at FROM messages "
                     "WHERE conv_id = ? ORDER BY id", (cid,))
    return ok({"conversation": dict(conv), "messages": [dict(r) for r in msgs]})


@router.get("/files/{fid}/download")
def admin_download(fid: int, admin: dict = Depends(current_admin)):
    """管理员下载任意客户的文件（上传原件或产出结果）。"""
    row = query_one("SELECT original_name, stored_path FROM files WHERE id = ?", (fid,))
    if row is None:
        return fail("NOT_FOUND", "文件不存在", status=404)
    path = BASE_DIR / row["stored_path"]
    if not path.exists():
        return fail("FILE_MISSING", "文件已不存在", status=404)
    return FileResponse(path, filename=row["original_name"],
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
