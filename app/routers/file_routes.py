"""文件端点：上传 / 列表 / 处理 / 下载 / 预览 / 删除。"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse

from ..auth import current_user
from ..config import BASE_DIR, get_config
from ..db import execute, query_all, query_one
from ..helpers import fail, ok
from ..services.excel_inspect import inspect_to_text, inspect_workbook, validate_xlsx
from ..services.excel_reader import load_sheet
from ..services.processor import get_progress, process_excel_request
from ..usage import log_usage

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["files"])

MAX_KEEP_FILES = 50  # 每用户保留最近文件数


def _file_row(file_id: int, user_id: int):
    return query_one("SELECT * FROM files WHERE id = ? AND user_id = ?", (file_id, user_id))


def _enforce_quota(user_id: int) -> None:
    """输入文件超出配额时删最旧（结果文件不计入配额）。删除失败仅记日志，不中断。"""
    try:
        rows = query_all(
            "SELECT id, stored_path FROM files WHERE user_id = ? AND kind = 'input' "
            "ORDER BY id DESC LIMIT -1 OFFSET ?",
            (user_id, MAX_KEEP_FILES))
        for r in rows:
            parent = (BASE_DIR / r["stored_path"]).parent
            try:
                for f in parent.iterdir():
                    f.unlink(missing_ok=True)
                parent.rmdir()
            except OSError:
                log.warning("清理旧文件目录失败（忽略） %s", parent)
            execute("DELETE FROM files WHERE id = ?", (r["id"],))
    except Exception:  # noqa: BLE001
        log.warning("清理用户 %s 超额文件失败（忽略）", user_id)


@router.post("/files/upload")
async def upload_file(request: Request, file: UploadFile = File(...),
                      conv_id: int | None = Form(default=None),
                      user: dict = Depends(current_user)):
    cfg = get_config()
    max_bytes = cfg.server.max_upload_mb * 1024 * 1024

    # 会话归属（可选）：传了就校验属于当前用户，文件归入该会话
    if conv_id is not None:
        from .chat_routes import _owned_conversation

        if _owned_conversation(int(conv_id), user["id"]) is None:
            return fail("NOT_FOUND", "会话不存在", status=404)

    # Content-Length 预检
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > max_bytes * 1.1:  # 留 multipart 开销余量
                return fail("FILE_TOO_LARGE",
                            f"文件超过大小上限 {cfg.server.max_upload_mb}MB", status=413)
        except ValueError:
            pass  # 非法 header 忽略，靠实际读取限制

    original_name = (file.filename or "未命名.xlsx").strip()
    if not original_name.lower().endswith((".xlsx",)):
        return fail("FILE_TYPE", "仅支持 .xlsx 格式文件", status=422)

    # 实际大小限制读取
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        return fail("FILE_TOO_LARGE",
                    f"文件超过大小上限 {cfg.server.max_upload_mb}MB", status=413)
    if not content:
        return fail("EMPTY_FILE", "上传的文件为空", status=422)

    # 存储：uuid 名（杜绝路径穿越），目录不挂静态路由
    file_dir = BASE_DIR / "data" / "users" / str(user["id"]) / "files" / uuid.uuid4().hex
    file_dir.mkdir(parents=True, exist_ok=True)
    stored = file_dir / "input.xlsx"
    try:
        stored.write_bytes(content)
    except OSError:
        return fail("STORAGE_ERROR", "文件保存失败，请重试", status=500)

    # 内容校验（扩展名 + 实际可打开双保险）
    bad = validate_xlsx(stored)
    if bad:
        _cleanup_dir(file_dir)
        return fail("FILE_INVALID", "这不是有效的 Excel 文件，请检查后重新上传", status=422)

    try:
        inspect = inspect_workbook(stored)
        meta = inspect_to_text(inspect)
        file_id = execute(
            "INSERT INTO files (user_id, kind, original_name, stored_path, size, status, meta_json, conv_id) "
            "VALUES (?, 'input', ?, ?, ?, 'ok', ?, ?)",
            (user["id"], original_name,
             stored.relative_to(BASE_DIR).as_posix(), len(content),
             json.dumps({"inspect": inspect, "text": meta[:4000]}, ensure_ascii=False),
             int(conv_id) if conv_id is not None else None),
        )
    except Exception:  # noqa: BLE001
        log.exception("上传落库失败")
        _cleanup_dir(file_dir)
        return fail("STORAGE_ERROR", "文件保存失败，请重试", status=500)

    log_usage(user["id"], "upload", {"file_id": file_id, "name": original_name})
    _enforce_quota(user["id"])

    return ok({"file_id": file_id, "original_name": original_name,
               "inspect": inspect, "inspect_text": meta})


def _cleanup_dir(d: Path) -> None:
    try:
        for f in d.iterdir():
            f.unlink(missing_ok=True)
        d.rmdir()
    except OSError:
        pass  # 兜底：清不掉不影响主流程


@router.get("/files")
def list_files(conv_id: int | None = None, user: dict = Depends(current_user)):
    """带 conv_id → 只返回该会话的文件（会话隔离）；不带 → 全部（主视图/兼容旧契约）。"""
    sql = ("SELECT id, kind, original_name, size, parent_id, status, created_at "
           "FROM files WHERE user_id = ?")
    params: tuple = (user["id"],)
    if conv_id is not None:
        sql += " AND conv_id = ?"
        params = (user["id"], int(conv_id))
    sql += " ORDER BY id DESC LIMIT 100"
    rows = query_all(sql, params)
    return ok({"files": [dict(r) for r in rows]})


@router.post("/process")
def process(payload: dict, user: dict = Depends(current_user)):
    # 契约：file_ids 数组（多文件）；兼容旧的 file_id 单字段
    file_ids = payload.get("file_ids")
    if not isinstance(file_ids, list):
        single = payload.get("file_id")
        file_ids = [single] if single else []
    try:
        file_ids = [int(x) for x in file_ids]
    except (TypeError, ValueError):
        return fail("VALIDATION_ERROR", "文件参数不合法", status=422)
    file_ids = list(dict.fromkeys(file_ids))  # 去重保序
    instruction = str(payload.get("instruction", "")).strip()
    conv_id = payload.get("conversation_id")
    # r49：file_ids 允许为空——无中生有建文件/按需求自动挂载会话目标文件由
    # processor._process_impl 处理（旧版此处 422 拦截导致「确认建文件」永远失败）
    if not instruction:
        return fail("VALIDATION_ERROR", "请填写处理需求", status=422)

    if conv_id:
        from .chat_routes import _owned_conversation

        if _owned_conversation(int(conv_id), user["id"]) is None:
            return fail("NOT_FOUND", "会话不存在", status=404)
        # 在哪个会话处理，输入文件就归入哪个会话（会话隔离：之后只在该会话显示）
        for fid in file_ids:
            execute("UPDATE files SET conv_id = ? WHERE id = ? AND user_id = ?",
                    (int(conv_id), fid, user["id"]))

    # v9 任务状态：页面关掉后后端仍会把任务跑完（同步端点在线程池执行，客户端断开不取消），
    # 落这条记录是为了客户重开会话时能看到「处理中/已中断」，而不是一片空白。
    job_id = execute(
        "INSERT INTO job_runs (user_id, conv_id, status, instruction) VALUES (?, ?, 'running', ?)",
        (user["id"], int(conv_id) if conv_id else None, instruction[:500]))
    try:
        result = process_excel_request(
            user_id=user["id"],
            file_ids=file_ids,
            instruction=instruction,
            conversation_id=int(conv_id) if conv_id else None,
        )
    except Exception as e:  # noqa: BLE001 状态兜底：异常也不能让任务永远停在 running
        execute("UPDATE job_runs SET status = 'failed', error = ?, "
                "updated_at = datetime('now', 'localtime') WHERE id = ?",
                (str(e)[:500], job_id))
        raise

    if result.get("ok"):
        execute("UPDATE job_runs SET status = 'done', summary = ?, "
                "updated_at = datetime('now', 'localtime') WHERE id = ?",
                (str(result.get("summary") or "")[:1000], job_id))
        return ok({**result, "job_id": job_id})
    execute("UPDATE job_runs SET status = 'failed', error = ?, "
            "updated_at = datetime('now', 'localtime') WHERE id = ?",
            (str(result.get("error", {}).get("message") or "")[:500], job_id))
    return fail(
        result.get("error", {}).get("code", "PROCESS_FAILED"),
        result.get("error", {}).get("message", "处理失败"),
        detail=result.get("error", {}).get("detail", ""),
    )


@router.get("/job/{conv_id}")
def job_status(conv_id: int, user: dict = Depends(current_user)):
    """会话最近一次处理任务的状态（前端重开页面时据此显示「处理中/已中断」）。"""
    from .chat_routes import _owned_conversation

    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    row = query_one(
        "SELECT id, status, instruction, summary, error, started_at, updated_at, "
        "(julianday('now', 'localtime') - julianday(started_at)) * 1440 AS mins "
        "FROM job_runs WHERE conv_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
        (conv_id, user["id"]))
    if row is None:
        return ok({"job": None})
    job = dict(row)
    mins = float(job.pop("mins", 0) or 0)
    # 运行超 20 分钟还没结束：几乎一定是服务重启/进程被杀，不能一直显示「处理中」
    if job["status"] == "running" and mins > 20:
        job["status"] = "interrupted"
    job["minutes"] = round(mins, 1)
    # 实时进度：running 时带阶段与百分比（前端每秒刷新「已进行 x%」，页面等待超时也不瞎等）
    if job["status"] == "running":
        job["progress"] = get_progress(conv_id)
    # done 时带出本次任务的产出文件：前端轮询到完成即可自动出结果卡，无需切会话刷新
    if job["status"] == "done":
        outs = query_all(
            "SELECT id, original_name FROM files "
            "WHERE conv_id = ? AND user_id = ? AND kind = 'output' AND created_at >= ? "
            "ORDER BY id", (conv_id, user["id"], job["started_at"] or ""))
        if not outs:
            # 原地更新（往已有文件追加/修改）不新建文件记录 → 按摘要里的《文件名》找回
            m = re.search(r"《([^》]+?)》", job["summary"] or "")
            if m:
                row = query_one(
                    "SELECT id, original_name FROM files WHERE conv_id = ? AND user_id = ? "
                    "AND original_name = ? ORDER BY id DESC LIMIT 1",
                    (conv_id, user["id"], m.group(1)))
                outs = [row] if row else []
        job["outputs"] = [{"file_id": r["id"], "name": r["original_name"]} for r in outs]
    return ok({"job": job})


@router.get("/files/{file_id}/download")
def download(file_id: int, user: dict = Depends(current_user)):
    row = _file_row(file_id, user["id"])
    if row is None:
        return fail("NOT_FOUND", "文件不存在或无权访问", status=404)
    path = BASE_DIR / row["stored_path"]
    if not path.exists():
        return fail("FILE_MISSING", "文件已不存在", status=404)
    # FileResponse 的 filename 会自动按 RFC5987 编码中文名
    return FileResponse(path, filename=row["original_name"],
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def _preview_cell(v):
    """预览单元格 → JSON 安全值：NaN/NaT→null、时间→文本、numpy 标量→原生类型。"""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (pd.Timestamp, datetime)):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return float(v)
    if isinstance(v, np.bool_):
        return bool(v)
    if isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


@router.get("/files/{file_id}/preview")
def preview(file_id: int, sheet: str | None = None, user: dict = Depends(current_user)):
    """只读预览：复用确定性读取器返回表头、列类型与全部数据行（与处理口径同源）。

    sheet 只在文件实际的 sheet 列表内生效，非法值回落第一个 sheet；
    任何解析失败转 422 明确错误，绝不 500。
    """
    row = _file_row(file_id, user["id"])
    if row is None:
        return fail("NOT_FOUND", "文件不存在或无权访问", status=404)
    path = BASE_DIR / row["stored_path"]
    if not path.exists():
        return fail("FILE_MISSING", "文件已不存在", status=404)
    try:
        warnings: list = []
        if path.suffix.lower() == ".csv":
            # 结果文件可能是 CSV：首行即表头，列类型由 pandas 推断
            df = pd.read_csv(path)
            sheets = ["CSV"]
            active = "CSV"
            columns = [{"name": str(c), "dtype": str(df[c].dtype)} for c in df.columns]
        else:
            import openpyxl

            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            sheets = list(wb.sheetnames)
            wb.close()
            active = sheet if sheet and sheet in sheets else (sheets[0] if sheets else None)
            df, meta = load_sheet(path, sheet=active)
            active = meta.get("sheet") or active
            columns = [{"name": c["name"], "dtype": c["dtype"]} for c in meta["columns"]]
            warnings = list(meta.get("warnings") or [])
            for c in meta["columns"]:
                warnings += [f"{c['name']}列：{w}" for w in (c.get("warnings") or [])]
        total = len(df)
        rows = [[_preview_cell(v) for v in r] for r in df.itertuples(index=False, name=None)]
        return ok({
            "file_id": file_id,
            "name": row["original_name"],
            "sheets": sheets,
            "sheet": active,
            "columns": columns,
            "rows": rows,
            "total_rows": total,
            "warnings": warnings[:20],
        })
    except Exception as e:  # noqa: BLE001
        log.warning("文件预览失败 file=%s: %s", file_id, e)
        return fail("PREVIEW_FAILED", "预览失败：文件可能已损坏或格式不支持", status=422)


@router.delete("/files/{file_id}")
def delete_file(file_id: int, user: dict = Depends(current_user)):
    row = _file_row(file_id, user["id"])
    if row is None:
        return fail("NOT_FOUND", "文件不存在或无权访问", status=404)
    path = BASE_DIR / row["stored_path"]
    try:
        path.unlink(missing_ok=True)
        parent = path.parent
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        log.warning("删除文件磁盘残留 file=%s（忽略）", file_id)
    execute("DELETE FROM files WHERE id = ?", (file_id,))
    log_usage(user["id"], "delete_file", {"file_id": file_id})
    return ok()
