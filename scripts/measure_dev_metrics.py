"""重测开发集度量：检索覆盖 / 平均证据分 / 实际转人工率。

为什么单独写：
  eval_blind_check.py 只输出「转人工判断准确率」，但录屏脚本里还要报
  检索覆盖、平均证据分、实际转人工率。这几个数一旦知识库或阈值变了就会变，
  直接抄旧数字等于编数据。

口径（与 11-06 一致，便于纵向对比）：
  检索覆盖 = 应答题中，召回文本覆盖 ≥50% 预期关键词的题数占比（代理口径，非语义覆盖）
  转人工率 = 实际判转人工的题数 / 全部题数（题库应转占比刻意偏高，不代表线上）
  证据分   = _calc_confidence 返回值，只统计走到检索这一步的题

跑法：cd D:/xiaoyun/backend && D:/python/python.exe ../scripts/measure_dev_metrics.py
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.chdir(ROOT / "backend")

from app.agent.intent_router import detect_high_risk, detect_unsupported_capability  # noqa: E402
from app.services.ai_suggestion import _calc_confidence  # noqa: E402
from app.services.rag import search_knowledge  # noqa: E402

COMPANY_ID = 1
THRESHOLD = 0.44
QUESTIONS = ROOT / "eval" / "questions.json"


def coverage(text: str, keywords: list[str]) -> float:
    if not keywords:
        return 0.0
    hit = sum(1 for k in keywords if k in text)
    return hit / len(keywords)


def main():
    data = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    qs = data["questions"]
    print(f"开发集 n={len(qs)}  阈值={THRESHOLD}\n")

    covered = covered_n = 0
    scores = []
    transfers = 0
    rule_transfers = 0
    low_conf = 0
    misses = []

    for q in qs:
        ruled = bool(detect_high_risk(q["question"])) or bool(
            detect_unsupported_capability(q["question"])
        )
        if ruled:
            rule_transfers += 1
            transfers += 1
            continue

        sources = search_knowledge(COMPANY_ID, q["question"], top_k=3)
        conf = _calc_confidence(sources, q["question"])
        scores.append(conf)
        if (not sources) or conf < THRESHOLD:
            transfers += 1
            if q["expected_behavior"] == "answer":
                low_conf += 1
                misses.append((q["id"], round(conf, 2), q["question"]))
            continue

        if q["expected_behavior"] == "answer":
            covered_n += 1
            text = "\n".join(s.get("text") or "" for s in sources)
            if coverage(text, q.get("expected_keywords") or []) >= 0.5:
                covered += 1

    n = len(qs)
    print("=== 结果 ===")
    print(f"  检索覆盖（应答题）   {covered}/{covered_n} = {covered / covered_n * 100:.1f}%")
    print(f"  平均证据分           {sum(scores) / len(scores):.2f}（n={len(scores)}）")
    print(f"  实际转人工率         {transfers}/{n} = {transfers / n * 100:.1f}%"
          f"（规则直接转 {rule_transfers}，低置信 {transfers - rule_transfers}）")
    print(f"  应答题被低置信拦住   {low_conf}")

    if misses:
        print("\n  应答题被拦住明细：")
        for mid, c, text in misses:
            print(f"    #{mid:<4} conf={c:<5} {text}")

    out = ROOT / "eval" / "dev_metrics_latest.json"
    out.write_text(json.dumps({
        "n": n, "threshold": THRESHOLD,
        "retrieval_coverage": round(covered / covered_n * 100, 1),
        "avg_evidence": round(sum(scores) / len(scores), 2),
        "transfer_rate": round(transfers / n * 100, 1),
        "rule_transfers": rule_transfers,
        "low_conf_transfers": transfers - rule_transfers,
        "missed_answer_ids": [m[0] for m in misses],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
