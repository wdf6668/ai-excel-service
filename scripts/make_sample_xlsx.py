"""生成样例 Excel（品名/单价/数量）供本地验证：python scripts/make_sample_xlsx.py"""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

OUT = Path(__file__).resolve().parent.parent / "sample.xlsx"


def main() -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "销售明细"
    ws.append(["品名", "单价", "数量", "日期"])
    rows = [
        ["苹果", 5.5, 120, "2026-10-01"],
        ["香蕉", 3.2, 80, "2026-10-01"],
        ["橙子", 6.0, 60, "2026-10-02"],
        ["苹果", 5.5, 200, "2026-10-02"],
        ["葡萄", 12.8, 45, "2026-10-03"],
        ["香蕉", 3.2, 150, "2026-10-03"],
    ]
    for r in rows:
        ws.append(r)
    wb.save(OUT)
    print(f"样例文件已生成：{OUT}")
    # 手工核对用的正确答案（供验证脚本比对）
    amount = sum(r[1] * r[2] for r in rows)
    print(f"参考：金额合计 = {amount:.2f}")


if __name__ == "__main__":
    main()
