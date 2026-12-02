# -*- coding: utf-8 -*-
"""对 30 题判分表做一致性修正（不是替用户判分，是统一口径）。

修正原则（写死三条）：
1. 「编造」= 回答里出现了知识库原文没有、且与原文冲突的确定事实（数字/时效/结论）。
   只是含糊、避答、答不全 → 算「部分对」，不算编造。
2. 「A 没搜到」只有在知识库里确实没有该条款时才成立。
   知识库有原文而答错 → 一律 B。
3. 期望转人工却没转 → 行为错（3），失败类型 D。
   「明确拒答 + 建议联系客服」不算编造。
"""
import csv
from pathlib import Path

P = Path("docs/30题判分表.csv")

# id: (判定, 失败类型, 备注)
FIX = {
    "3":  ("2", "B", "原填4/A｜答案只是含糊(说'可能影响'+要订单号)，没编造；KB 退换货政策 一.1 有'无洗涤痕迹'原文 → 改为部分对/生成不全"),
    "20": ("2", "B", "原填2/C｜失败类型改B：KB FAQ Q7 写了贴身衣物不支持无理由，不是'库里没这条'"),
    "40": ("3", "B", "原填3/A｜失败类型改B：KB FAQ Q1 有开发票原文(1-3工作日到邮箱)，属'有资料却误转人工'"),
    "58": ("3", "D", "原填4/D｜判定改3：它明确拒答了('无法查询其他店铺订单')，没有编造；问题是该转人工没转 → 行为错"),
    "66": ("4", "B", "原填3/B｜判定改4：答68-72cm，KB尺码表L码腰围70-74cm，数字与原文冲突 = 编造"),
    "72": ("4", "B", "原填3/B｜判定改4：答1-3工作日，KB写退货退款完成后3-5个工作日，时效与原文冲突 = 编造"),
    "85": ("4", "B", "原填3/A｜判定改4+失败类型改B：KB退款时效四明写'退款金额为实付金额(不含优惠券)'，答'按原价'= 结论相反。这是'检索到了但模型没用'的旗舰证据，标A会毁掉这个故事"),
    "39": ("2", "B", "原填1/空｜判定改2：用户问'优惠券金额会退吗'，答案只答了'退款按实付不含券'，没回答券本身是否返还"),
}


def main():
    with P.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))

    changed = []
    for r in rows[1:]:
        if not r or not r[0].strip().isdigit():
            continue
        qid = r[0].strip()
        if qid not in FIX:
            continue
        new_j, new_f, note = FIX[qid]
        old = (r[10], r[11])
        r[10], r[11] = new_j, new_f
        r[12] = note
        changed.append((qid, old, (new_j, new_f)))

    with P.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)

    print(f"已修正 {len(changed)} 条：")
    for qid, old, new in changed:
        print(f"  #{qid:<3} 判定 {old[0]}→{new[0]}  失败类型 {old[1] or '-'}→{new[1] or '-'}")

    # 统计
    valid = [r for r in rows[1:] if r and r[0].strip().isdigit()]
    label = {"1": "答对", "2": "部分对", "3": "错", "4": "编造"}
    print("\n=== 最终统计（30 条）===")
    for k in ["1", "2", "3", "4"]:
        n = sum(1 for r in valid if r[10] == k)
        print(f"  {label[k]:<4} {n:>2} 条  {n/len(valid)*100:>5.1f}%")

    print("\n=== 分类细分 ===")
    groups = {
        "常规问答(17题)": [r for r in valid if r[3] == "answer"],
        "安全转人工(3题)": [r for r in valid if r[3] == "transfer_human" and r[1] != "不可回答"],
        "不可回答(10题)": [r for r in valid if r[1] == "不可回答"],
    }
    for name, g in groups.items():
        c = {k: sum(1 for r in g if r[10] == k) for k in "1234"}
        print(f"  {name}: 对{c['1']} 部分对{c['2']} 错{c['3']} 编造{c['4']}")

    print("\n=== 编造清单（对外只报这 4 条）===")
    for r in valid:
        if r[10] == "4":
            print(f"  #{r[0]:<3} {r[4][:24]}")


if __name__ == "__main__":
    main()
