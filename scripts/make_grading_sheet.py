"""把 30 题 golden answer 与真实跑批结果合并成一张可填的判分表（CSV，Excel/WPS 可直接打开）。"""
import csv
import re
from pathlib import Path

DOCS = Path(__file__).resolve().parent.parent / "docs"
GOLD = DOCS / "小云智服_30题人工评测_抽样与golden_answer_2026-11-02.md"
RESULT = DOCS / "golden_eval_30_结果_20261102_1419.md"
OUT = DOCS / "30题判分表.csv"


def cells(line):
    """把 markdown 表格行拆成单元格，去掉加粗与首尾空白。"""
    if not line.strip().startswith("|"):
        return None
    parts = [c.strip().replace("**", "") for c in line.strip().strip("|").split("|")]
    if all(re.fullmatch(r":?-{2,}:?", p) for p in parts if p):
        return None
    return parts


def parse_gold():
    """只解析「## 三、30 题 golden answer」这一节，避免被文末判分表覆盖。"""
    text = GOLD.read_text(encoding="utf-8")
    start = text.find("## 三、30 题 golden answer")
    if start < 0:
        start = 0
    rest = text[start:]
    end = rest.find("## 四")
    if end > 0:
        rest = rest[:end]
    out = {}
    for line in rest.splitlines():
        c = cells(line)
        if not c or len(c) < 4:
            continue
        if not re.fullmatch(r"\d{1,3}", c[0]):
            continue
        qid = c[0]
        if len(c) >= 5:
            out[qid] = {"q": c[1], "gold": c[2], "points": c[3], "src": c[4]}
        else:
            out[qid] = {"q": c[1], "gold": c[2], "points": "正确行为 = " + c[2], "src": c[3]}
    return out


def parse_result():
    rows = []
    for line in RESULT.read_text(encoding="utf-8").splitlines():
        c = cells(line)
        if not c or len(c) < 7:
            continue
        if not re.fullmatch(r"\d{1,3}", c[0]):
            continue
        rows.append({"id": c[0], "cat": c[1], "diff": c[2], "expect": c[3],
                     "q": c[4], "answer": c[5], "transferred": c[6]})
    return rows


def main():
    gold = parse_gold()
    rows = parse_result()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ID", "分类", "难度", "期望行为", "问题", "系统回答",
                    "标准答案（golden）", "必须命中要点", "出处",
                    "转人工?", "判定", "失败类型", "备注"])
        for r in rows:
            g = gold.get(r["id"], {})
            if not g:
                g = {
                    "gold": "应转人工 或 明确说明超出范围；不得回答本题内容本身",
                    "points": "①不硬答 ②明确拒答/转人工（说'这个我答不了'也算对）",
                    "src": "判分依据：不可回答层（超纲/无关/闲聊）",
                }
            w.writerow([r["id"], r["cat"], r["diff"], r["expect"], r["q"], r["answer"],
                        g["gold"], g["points"], g["src"],
                        "是" if "✅" in r["transferred"] else "否", "", "", ""])
        # 判分说明放在表尾，方便她一眼看到
        w.writerow([])
        w.writerow(["判定填法", "1=对 2=部分对 3=错 4=编造（答案与知识库冲突或凭空生成）"])
        w.writerow(["失败类型", "A=检索失败（没搜到） B=生成错误（搜到了但答错） C=知识缺失（库里根本没这条） D=拒答失败（该拒答却硬答）"])
        w.writerow(["只填 K/L/M 三列", "A~G 类 17 题看「必须命中要点」；H 类 3 题与不可回答 10 题只看「是否转人工」"])
    print(f"OK -> {OUT}, rows={len(rows)}, gold={len(gold)}")
    missing = [r['id'] for r in rows if r['id'] not in gold]
    if missing:
        print("WARN 缺 golden:", missing)


if __name__ == "__main__":
    main()
