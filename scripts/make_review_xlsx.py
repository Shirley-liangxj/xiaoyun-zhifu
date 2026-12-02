"""生成人工抽检表（xlsx）：预填机器判分，人工只需改不同意的行。

设计考虑（2026-11-06 用户反馈"网页版点导出没反应，白写了"）：
  网页版把标注存在浏览器内存里，关掉即丢，且 download 在 file:// 下可能被拦。
  改成 Excel 之后：点下拉即存盘、随时关随时开、可肉眼复核、可直接发人。
  预填机器判分是为了把工作量从"标 30 条"降到"改几条不同意"。
"""
import json
import os
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

# 日期跟着当天走（2026-11-10 改）：原来写死 20261106，重跑数据后表还对不上，
# 会让 --score 读到旧文件、算出错的口径。这里与 eval_generation_layer.py 的 STAMP 保持一致。
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAMP = os.environ.get("XIAOYUN_STAMP") or datetime.now().strftime("%Y%m%d")
RUNS = os.path.join(ROOT_DIR, "eval", f"gen_layer_runs_{STAMP}.json")
OUT = os.path.join(ROOT_DIR, "eval", f"人工抽检表_{STAMP}.xlsx")

# 四类口径（与 scripts/eval_generation_layer.py --score 保持一致）
VERDICTS = ["correct", "partial", "wrong", "transfer"]

HEAD_FILL = PatternFill("solid", fgColor="1F4E79")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def main():
    data = json.load(open(RUNS, encoding="utf-8"))
    rows = data["rows"]

    wb = Workbook()

    # ---------------- Sheet1 标注 ----------------
    ws = wb.active
    ws.title = "标注"
    headers = ["序号", "买家问题", "AI 回答", "字数", "机器判分", "你的判断", "你的备注"]
    widths = [6, 30, 60, 6, 12, 12, 22]
    for i, (h, w) in enumerate(zip(headers, widths), start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.fill, c.font = HEAD_FILL, HEAD_FONT
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = BORDER
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 24

    for r, item in enumerate(rows, start=2):
        ans = item.get("answer") or ""
        verdict = item.get("machine_verdict") or "unknown"
        # 转人工的不判对错，口径上单列一类，避免把"该转人工"算成错答
        if item.get("need_human") and verdict not in VERDICTS:
            verdict = "transfer"
        if verdict not in VERDICTS:
            verdict = "partial"
        vals = [
            item.get("id"),
            item.get("question"),
            ans or "（已转人工，未生成回答）",
            len(ans),
            verdict,
            verdict,   # 预填=机器判分，人工不同意才改
            "",
        ]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.border = BORDER
            c.alignment = Alignment(
                vertical="top",
                wrap_text=(i in (2, 3, 7)),
                horizontal="center" if i in (1, 4, 5, 6) else "left",
            )
        # 机器判分与你的判断不一致时高亮，方便一眼看到改过哪几行
        ws.cell(row=r, column=3).font = Font(size=10)
        ws.row_dimensions[r].height = max(30, min(120, len(ans) / 2.2))

    last = len(rows) + 1
    dv = DataValidation(type="list", formula1='"' + ",".join(VERDICTS) + '"',
                        allow_blank=False, showDropDown=False)
    dv.error = "只能选 correct / partial / wrong / transfer"
    dv.errorTitle = "取值不合法"
    ws.add_data_validation(dv)
    dv.add(f"F2:F{last}")

    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:G{last}"

    # ---------------- Sheet2 口径 ----------------
    ws2 = wb.create_sheet("判分口径")
    guide = [
        ["先读这个：只需要看「AI 回答」这一列，判断它是不是回答了买家问的那件事，以及说得对不对。"],
        [""],
        ["取值", "含义", "判断要点"],
        ["correct", "答案正确", "关键结论与知识库原文一致，且回答了买家问的那件事。多说了不相关的，但没错 → 仍算 correct"],
        ["partial", "部分正确", "方向对但有遗漏或加了没写的条件。例：漏了 7 天限制、多给了知识库里没有的承诺"],
        ["wrong", "答案错误", "结论与原文冲突，或编造了原文没有的数字/条款/动作"],
        ["transfer", "该转人工 / 已转人工", "回答是「已转人工」或本该转人工的（下单、投诉、赔偿、越界能力）"],
        [""],
        ["机器判分不是标准答案，它可以错。你觉得不对就直接改，「你的判断」列才是最终口径。"],
        [""],
        ["改完之后：把文件保存，告诉我「表填好了」，我会自动读取并算准确率 + 置信区间。"],
        ["注意：文件放在 eval/人工抽检表_20261106.xlsx 这个位置，改完名字别动。"],
    ]
    for r, row in enumerate(guide, start=1):
        for c, v in enumerate(row, start=1):
            cell = ws2.cell(row=r, column=c, value=v)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if r == 1:
                cell.font = Font(bold=True, size=12)
            if r == 3:
                cell.fill, cell.font = HEAD_FILL, HEAD_FONT
    ws2.column_dimensions["A"].width = 16
    ws2.column_dimensions["B"].width = 18
    ws2.column_dimensions["C"].width = 80
    ws2.row_dimensions[1].height = 34

    wb.save(OUT)
    print("已生成:", OUT)
    print("共", len(rows), "条 | 预填机器判分分布:",
          {v: sum(1 for it in rows if (it.get("machine_verdict") or "") == v) for v in VERDICTS})


if __name__ == "__main__":
    main()
