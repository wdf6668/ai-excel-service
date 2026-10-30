"""端到端验证脚本（本地、无需真实 LLM Key）。

用法：
  python scripts/e2e_test.py phase1   # api 模式未配置 key：错误路径/上传/隔离/配额
  python scripts/e2e_test.py phase2   # file 模式：全链路计算正确性 + 故障注入
前置：服务已启动（python run.py），样例文件已生成（python scripts/make_sample_xlsx.py）
"""
from __future__ import annotations

import io
import sys
import time
import uuid
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8000"
PROJECT = Path(__file__).resolve().parent.parent
SAMPLE = PROJECT / "sample.xlsx"

results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond), info))
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {info}" if info and not cond else ""))


def new_client() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=180)


def register(c: httpx.Client, prefix: str = "u") -> str:
    name = f"{prefix}{uuid.uuid4().hex[:8]}"
    r = c.post("/api/auth/register", json={"username": name, "password": "pass123456"})
    assert r.json().get("ok"), r.text
    return name


# ---------------- phase1: api 模式（key 为空）----------------
def phase1() -> None:
    print("== Phase 1: api 模式未配置 key 的错误路径与基础功能 ==")
    with new_client() as c:
        # 健康与品牌
        h = c.get("/api/health").json()
        check("health ok", h.get("ok") is True, str(h))
        check("llm_configured=false", h.get("llm_configured") is False, str(h))
        check("mode=api", h.get("llm_mode") == "api", str(h))

        b = c.get("/api/branding").json()
        check("branding 返回站点字段", b.get("ok") and "title" in b and "primary_color" in b, str(b))

        index = c.get("/")
        check("首页可访问", index.status_code == 200 and "<title>" in index.text)

        # 注册登录
        name = register(c, "a")
        me = c.get("/api/auth/me").json()
        check("注册后 /me 正常", me.get("ok") and me["user"]["username"] == name, str(me))

        # 未登录访问
        with new_client() as anon:
            r = anon.get("/api/files")
            check("未登录 401 结构化", r.status_code == 401 and r.json().get("ok") is False
                  and r.json()["error"]["code"] == "UNAUTHENTICATED", r.text)

        # 聊天 → LLM_NOT_CONFIGURED，历史有错误占位
        conv = c.post("/api/conversations", json={"title": "测试会话"}).json()
        conv_id = conv["id"]
        r = c.post(f"/api/conversations/{conv_id}/messages", json={"content": "帮我算个合计"}).json()
        check("聊天返回 LLM_NOT_CONFIGURED", r.get("ok") is False
              and r["error"]["code"] == "LLM_NOT_CONFIGURED", str(r))
        msgs = c.get(f"/api/conversations/{conv_id}/messages").json()["messages"]
        check("错误占位已落库(历史完整)",
              any(m["role"] == "error" for m in msgs) and any(m["role"] == "user" for m in msgs),
              str(msgs)[-300:])

        # 上传合法样例
        with open(SAMPLE, "rb") as f:
            r = c.post("/api/files/upload", files={"file": ("样例.xlsx", f, "application/vnd.ms-excel")}).json()
        check("上传样例成功", r.get("ok") is True and "file_id" in r, str(r)[:300])
        file_id = r.get("file_id")
        insp = r.get("inspect") or {}
        sheet_names = [s["name"] for s in insp.get("sheets", [])]
        check("结构解析含销售明细sheet", "销售明细" in sheet_names, str(sheet_names))
        check("结构解析含表头", any("品名" in (s.get("headers") or []) for s in insp.get("sheets", [])),
              str(insp)[:300])

        # 非法文件
        fake = io.BytesIO(b"this is not an excel file")
        r = c.post("/api/files/upload", files={"file": ("fake.xlsx", fake, "application/octet-stream")}).json()
        check("假xlsx被拒绝", r.get("ok") is False and r["error"]["code"] == "FILE_INVALID", str(r))

        r = c.post("/api/files/upload", files={"file": ("a.txt", io.BytesIO(b"hi"), "text/plain")}).json()
        check("txt扩展名被拒绝", r.get("ok") is False and r["error"]["code"] == "FILE_TYPE", str(r))

        # 超大文件（>10MB）
        big = io.BytesIO(b"\x00" * (11 * 1024 * 1024))
        r = c.post("/api/files/upload", files={"file": ("big.xlsx", big, "application/octet-stream")}).json()
        check("超大文件被拒绝", r.get("ok") is False and r["error"]["code"] in ("FILE_TOO_LARGE", "FILE_INVALID"),
              str(r)[:200])

        # process → LLM_NOT_CONFIGURED
        r = c.post("/api/process", json={"file_id": file_id, "instruction": "加一列金额"}).json()
        check("process返回LLM_NOT_CONFIGURED", r.get("ok") is False
              and r["error"]["code"] == "LLM_NOT_CONFIGURED", str(r))

        # 多文件契约：file_ids 数组（校验在 LLM 之前不生效时也应返回结构化错误）
        r = c.post("/api/process", json={"file_ids": [], "instruction": "x"}).json()
        check("空file_ids被拒绝", r.get("ok") is False
              and r["error"]["code"] == "VALIDATION_ERROR", str(r))
        r = c.post("/api/process", json={"file_ids": [file_id, "bad"], "instruction": "x"}).json()
        check("非法file_ids被拒绝", r.get("ok") is False
              and r["error"]["code"] == "VALIDATION_ERROR", str(r))

        # 跨账号隔离
        with new_client() as c2:
            register(c2, "b")
            r = c2.get(f"/api/files/{file_id}/download")
            check("B无法下载A的文件", r.status_code == 404 and r.json().get("ok") is False, r.text[:200])
            r = c2.post("/api/process", json={"file_id": file_id, "instruction": "x"}).json()
            check("B无法处理A的文件", r.get("ok") is False and r["error"]["code"] == "FILE_NOT_FOUND", str(r))
            r = c2.post("/api/process", json={"file_ids": [file_id], "instruction": "x"}).json()
            check("B无法处理A的文件(file_ids)", r.get("ok") is False
                  and r["error"]["code"] == "FILE_NOT_FOUND", str(r))

        # 使用记录
        u = c.get("/api/usage").json()
        actions = [x["action"] for x in u.get("records", [])]
        check("使用记录含注册/上传/聊天", {"register", "upload", "chat_error"}.issubset(set(actions)),
              str(actions))

        # 按天记录 /api/records
        rec = c.get("/api/records").json()
        check("records ok", rec.get("ok") is True and isinstance(rec.get("days"), list), str(rec)[:300])
        days = rec.get("days") or []
        check("records 按天非空", len(days) >= 1, str(len(days)))
        if days:
            d0 = days[0]
            check("records 含日期/会话/文件", "date" in d0 and "conversations" in d0 and "files" in d0, str(d0)[:300])
            conv_ids = {cv["id"] for cv in d0["conversations"]}
            check("records 含测试会话消息", conv_id in conv_ids
                  and any(cv.get("messages") for cv in d0["conversations"] if cv["id"] == conv_id),
                  str(sorted(conv_ids)))
            check("records 含当天文件", len(d0["files"]) >= 1, str(len(d0.get("files", []))))
            check("records 日期格式 YYYY-MM-DD", len(d0.get("date", "")) == 10, str(d0.get("date")))

        # 登出
        c.post("/api/auth/logout")
        r = c.get("/api/auth/me")
        check("登出后401", r.status_code == 401, r.text[:200])


# ---------------- phase2: file 模式全链路 ----------------
def phase2() -> None:
    print("== Phase 2: file 模式（本地脚本替代LLM）全链路 + 故障注入 ==")
    with new_client() as c:
        h = c.get("/api/health").json()
        check("mode=file", h.get("llm_mode") == "file", str(h))

        name = register(c, "t")
        conv = c.post("/api/conversations", json={"title": "处理会话"}).json()
        conv_id = conv["id"]

        with open(SAMPLE, "rb") as f:
            up = c.post("/api/files/upload", files={"file": ("样例.xlsx", f)}).json()
        file_id = up["file_id"]

        # 正常全链路
        t0 = time.time()
        r = c.post("/api/process", json={
            "file_id": file_id,
            "instruction": "新增金额列=单价*数量",
            "conversation_id": conv_id,
        }).json()
        cost = time.time() - t0
        check("处理成功", r.get("ok") is True, str(r)[:500])
        if not r.get("ok"):
            return

        check("返回摘要/轮次（代码已不下发给前端）", bool(r.get("summary")) and r.get("rounds") == 1
              and "code" not in r, str({k: r.get(k) for k in ('summary', 'rounds')}))
        check("outputs 数组(旧单文件也返回)", isinstance(r.get("outputs"), list) and len(r["outputs"]) == 1
              and r["outputs"][0]["file_id"] == r.get("output_file_id"), str(r.get("outputs")))

        # 下载并用 pandas 核对数字
        dl = c.get(f"/api/files/{r['output_file_id']}/download")
        check("下载成功", dl.status_code == 200 and len(dl.content) > 500, f"status={dl.status_code}")

        import pandas as pd
        from openpyxl import load_workbook

        out = PROJECT / "data" / "_verify.xlsx"
        out.write_bytes(dl.content)
        wb = load_workbook(out)
        ws = wb["销售明细"] if "销售明细" in wb.sheetnames else wb.active
        headers = [cell.value for cell in ws[1]]
        check("含金额列", "金额" in headers, str(headers))
        if "金额" in headers:
            idx = headers.index("金额") + 1
            col = [ws.cell(row=i, column=idx).value for i in range(2, ws.max_row + 1)]
            expect = [ws.cell(row=i, column=2).value * ws.cell(row=i, column=3).value
                      for i in range(2, ws.max_row + 1)]
            check("金额逐行 = 单价*数量", all(abs((a or 0) - e) < 1e-6 for a, e in zip(col, expect)),
                  f"{col} vs {expect}")
            check("合计 = 3432.00", abs(sum(col) - 3432.0) < 1e-6, str(sum(col)))
        out.unlink(missing_ok=True)

        # 会话摘要落库
        msgs = c.get(f"/api/conversations/{conv_id}/messages").json()["messages"]
        check("处理摘要写回会话", any(m["role"] == "assistant" and "处理" in m["content"] for m in msgs),
              str(msgs)[-300:])

        # 使用记录
        u = c.get("/api/usage").json()
        check("记录了 process 动作", any(x["action"] == "process" for x in u["records"]))

        print(f"  (处理耗时 {cost:.1f}s)")

        # 文件列表含输入与输出
        fs = c.get("/api/files").json()["files"]
        kinds = {f["kind"] for f in fs}
        check("文件列表含 input/output", {"input", "output"} <= kinds, str(kinds))

        print(f"  注：故障注入（报错脚本/超时脚本）需切换 mock_script_path 后重启服务单独执行，"
              f"见 docs/test_checklist.md 步骤5")


# ---------------- phase2_multi: 多文件输入 / 多文件输出 ----------------
def phase2_multi() -> None:
    """file 模式下上传 2 个文件，file_ids 提交，断言输出 2 个结果文件且数字正确。"""
    print("== Phase 2M: 多文件输入 / 多文件输出 ==")
    with new_client() as c:
        h = c.get("/api/health").json()
        check("mode=file", h.get("llm_mode") == "file", str(h))

        register(c, "m")
        ids = []
        for n in ("A表.xlsx", "B表.xlsx"):
            with open(SAMPLE, "rb") as f:
                up = c.post("/api/files/upload", files={"file": (n, f)}).json()
            check(f"上传 {n}", up.get("ok") is True, str(up)[:200])
            ids.append(up["file_id"])

        t0 = time.time()
        r = c.post("/api/process", json={
            "file_ids": ids,
            "instruction": "两个表都新增金额列，并生成汇总",
        }).json()
        cost = time.time() - t0
        check("多文件处理成功", r.get("ok") is True, str(r)[:500])
        if not r.get("ok"):
            print(f"  (耗时 {cost:.1f}s)")
            return

        outputs = r.get("outputs") or []
        check("输出 2 个结果文件", len(outputs) == 2, str(outputs))
        check("旧字段兼容=第一个输出", r.get("output_file_id") == outputs[0]["file_id"], str(r.get("output_file_id")))

        import pandas as pd

        for i, o in enumerate(outputs, 1):
            dl = c.get(f"/api/files/{o['file_id']}/download")
            check(f"下载输出{i} {o['name']}", dl.status_code == 200 and len(dl.content) > 300,
                  f"status={dl.status_code}")
            out = PROJECT / f"data/_verify_multi_{i}.xlsx"
            out.write_bytes(dl.content)
            try:
                if "汇总" in o["name"]:
                    df = pd.read_excel(out, sheet_name="汇总")
                    total_col = df["金额合计"].tolist()
                    check("汇总总计=6864.00(3432*2)", abs(total_col[-1] - 6864.0) < 1e-6, str(total_col))
                    check("汇总行数=3(文件A/文件B/总计)", len(df) == 3, str(len(df)))
                else:
                    df = pd.read_excel(out)
                    check(f"输出{i} 含金额列", "金额" in df.columns, str(df.columns.tolist()))
                    check(f"输出{i} 合计=3432.00", abs(df["金额"].sum() - 3432.0) < 1e-6, str(df["金额"].sum()))
            finally:
                out.unlink(missing_ok=True)

        # 会话摘要提示多文件
        fs = c.get("/api/files").json()["files"]
        check("文件列表含 2 输入 2 输出",
              sum(1 for f in fs if f["kind"] == "input") >= 2
              and sum(1 for f in fs if f["kind"] == "output") >= 2, str(len(fs)))

        # 按天记录包含全部输入输出文件
        rec = c.get("/api/records").json()
        days = rec.get("days") or []
        today = next((d for d in days if d["date"] == time.strftime("%Y-%m-%d")), None)
        check("records 含今天", today is not None, str([d["date"] for d in days]))
        if today:
            out_names = [f["name"] for f in today["files"] if f["kind"] == "output"]
            check("records 含 2 个输出文件", len(set(out_names)) >= 2, str(out_names))

        print(f"  (多文件处理耗时 {cost:.1f}s)")

        # 单文件结果数仍为 1（默认单输出不被破坏）
        r2 = c.post("/api/process", json={"file_ids": [ids[0]], "instruction": "单文件处理"}).json()
        check("单文件仍输出 1 个", r2.get("ok") is True and len(r2.get("outputs") or []) == 1,
              str(r2.get("outputs")))


# ---------------- phase3: 故障注入（需先切换 mock_script_path 并重启服务）----------------
def phase3() -> None:
    """预期 config 指向 debug_fail.py 或 debug_infinite.py：
    断言返回结构化错误（含重试提示与报错详情），且服务仍存活可用。"""
    print("== Phase 3: 故障注入（报错/死循环脚本）==")
    with new_client() as c:
        h = c.get("/api/health").json()
        check("故障期间服务存活(health)", h.get("ok") is True, str(h))

        register(c, "f")
        with open(SAMPLE, "rb") as f:
            up = c.post("/api/files/upload", files={"file": ("样例.xlsx", f)}).json()
        t0 = time.time()
        r = c.post("/api/process", json={"file_id": up["file_id"], "instruction": "任意需求"}).json()
        cost = time.time() - t0
        check("返回结构化错误", r.get("ok") is False and r.get("error", {}).get("code") == "PROCESS_FAILED",
              str(r)[:400])
        check("含重试提示", "重试" in r.get("error", {}).get("message", ""), str(r)[:300])
        check("含报错详情", bool(r.get("error", {}).get("detail")), str(r)[:400])
        check("服务未挂死", c.get("/api/health").json().get("ok") is True)
        print(f"  (故障处理耗时 {cost:.1f}s)")


def summary() -> int:
    failed = [r for r in results if not r[1]]
    print(f"\n结果：{len(results) - len(failed)}/{len(results)} 通过")
    for name, _, info in failed:
        print(f"  FAIL: {name} — {info}")
    return 1 if failed else 0


if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "phase1"
    {"phase1": phase1, "phase2": phase2, "phase2_multi": phase2_multi,
     "phase3": phase3}[phase]()
    sys.exit(summary())
