# file 模式验证脚本：新增“金额”列 = 单价 × 数量（模拟 LLM 生成的代码）
# 单文件：只写 OUTPUT_PATH（1 个结果）；多文件（存在 FILE_2_PATH）：额外输出 1 个汇总文件到 OUTPUT_DIR
from openpyxl import Workbook, load_workbook


def process_one(path):
    wb = load_workbook(path)
    ws = wb["销售明细"] if "销售明细" in wb.sheetnames else wb.active
    headers = [c.value for c in ws[1]]
    c_price = headers.index("单价") + 1
    c_qty = headers.index("数量") + 1
    amount_col = len(headers) + 1
    ws.cell(row=1, column=amount_col, value="金额")
    total = 0.0
    rows = ws.max_row - 1
    for row in range(2, ws.max_row + 1):
        price = ws.cell(row=row, column=c_price).value or 0
        qty = ws.cell(row=row, column=c_qty).value or 0
        amount = price * qty
        ws.cell(row=row, column=amount_col, value=round(amount, 2))
        total += amount
    return wb, ws, rows, total


wb1, ws1, rows1, total1 = process_one(INPUT_PATH)
wb1.save(OUTPUT_PATH)

# 是否为多文件请求（runner 只注入实际存在的 FILE_N_PATH）
try:
    p2 = FILE_2_PATH
    multi = True
except NameError:
    p2 = ""
    multi = False

if multi:
    wb2, ws2, rows2, total2 = process_one(p2)
    summary_wb = Workbook()
    s = summary_wb.active
    s.title = "汇总"
    s.append(["来源", "行数", "金额合计"])
    s.append(["文件A", rows1, round(total1, 2)])
    s.append(["文件B", rows2, round(total2, 2)])
    s.append(["总计", rows1 + rows2, round(total1 + total2, 2)])
    summary_wb.save(OUTPUT_DIR + "/多文件汇总.xlsx")
    print(f"处理完成：共2个文件 {rows1 + rows2} 行，金额总计 {total1 + total2:.2f}")
else:
    print(f"处理完成：新增金额列，共{rows1}行，金额合计 {total1:.2f}")
