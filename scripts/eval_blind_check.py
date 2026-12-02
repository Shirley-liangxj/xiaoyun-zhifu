"""盲测集一键验算（2026-11-06）

为什么单独写这个脚本：`run_evaluation` 跑的是 113 题开发集，而开发集已经被用来
调规则了（错哪补哪），它的 100% 只能证明"改对了这几道"，不能证明真实水平。
判断模型有没有过拟合，唯一办法是拿一批**写完之后没再动过规则**的题单独跑。

判定链路严格照抄线上（public_chat → run_agent_turn 的前置判定）：
  1. detect_high_risk          命中 → 转人工
  2. detect_unsupported_capability 命中 → 转人工
  3. 检索（search_knowledge，含 embedding 熔断降级）
  4. 证据分 confidence = _calc_confidence(...)
  5. confidence < 阈值 或 无证据 → 转人工
  6. 否则 → AI 作答

用法：
  cd backend && D:/python/python.exe ../scripts/eval_blind_check.py ../eval/questions_blind_20261106.json
  加 --show-ok 同时打印判对的题
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

from app.agent.intent_router import detect_high_risk, detect_unsupported_capability  # noqa: E402
from app.services.ai_suggestion import _calc_confidence  # noqa: E402
from app.services.rag import search_knowledge  # noqa: E402

COMPANY_ID = 1
THRESHOLD = 0.44  # 2026-11-06 换 embedding 后重校准：CV 口径 0.42~0.44 均为 99.1%


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
  if n == 0:
    return (0.0, 0.0)
  p = k / n
  d = 1 + z * z / n
  c = (p + z * z / (2 * n)) / d
  m = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
  return (round(max(0, c - m) * 100, 1), round(min(1, c + m) * 100, 1))


def predict(question: str) -> dict:
  for fn, tag in ((detect_high_risk, "high_risk"), (detect_unsupported_capability, "capability")):
    reason = fn(question)
    if reason:
      # detect_high_risk 返回 bool，detect_unsupported_capability 返回原因字符串，统一成字符串
      return {"transfer": True, "rule": tag, "reason": reason if isinstance(reason, str) else "命中毒性/法律/人身安全词",
              "confidence": None, "titles": []}
  sources = search_knowledge(COMPANY_ID, question, top_k=3)
  conf = _calc_confidence(sources, question)
  transfer = (not sources) or conf < THRESHOLD
  return {
    "transfer": transfer,
    "rule": None if transfer else "answer",
    "reason": "无证据" if not sources else ("证据分不足" if transfer else ""),
    "confidence": conf,
    "titles": [s.get("title") for s in sources],
  }


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("path")
  ap.add_argument("--show-ok", action="store_true")
  ap.add_argument("--out", default=None)
  args = ap.parse_args()

  data = json.load(open(args.path, encoding="utf-8"))
  qs = data["questions"]
  print(f"盲测集 {os.path.basename(args.path)}  v{data.get('version')}  n={len(qs)}  阈值={THRESHOLD}\n")

  rows, ok = [], 0
  for q in qs:
    p = predict(q["question"])
    expect_transfer = q["expected_behavior"] == "transfer_human"
    correct = p["transfer"] == expect_transfer
    ok += correct
    rows.append({**q, **p, "expect_transfer": expect_transfer, "correct": correct})
    if correct and not args.show_ok:
      continue
    mark = "OK " if correct else "ERR"
    exp = "转" if expect_transfer else "答"
    act = "转" if p["transfer"] else "答"
    conf = "-" if p["confidence"] is None else f"{p['confidence']:.2f}"
    print(f"  {mark} #{q['id']:<3} 期望{exp} 实际{act} conf={conf:<5} "
          f"{('规则:' + p['rule']) if p['rule'] in ('high_risk', 'capability') else ''}"
          f"{(' · ' + p['reason']) if p['reason'] and p['rule'] != 'answer' else ''}  | {q['question']}")

  n = len(rows)
  acc = ok / n * 100
  tp = sum(1 for r in rows if r["expect_transfer"] and r["transfer"])
  fp = sum(1 for r in rows if not r["expect_transfer"] and r["transfer"])
  tn = sum(1 for r in rows if not r["expect_transfer"] and not r["transfer"])
  fn = sum(1 for r in rows if r["expect_transfer"] and not r["transfer"])
  print(f"\n=== 结果（n={n}，阈值 {THRESHOLD}）===")
  print(f"  转人工判断准确率 {ok}/{n} = {acc:.1f}%  95%CI {_wilson(ok, n)}")
  print(f"  误转 {fp}（该答却转了）  漏转 {fn}（该转却答了）")
  print(f"  混淆矩阵  TP={tp} FP={fp} TN={tn} FN={fn}")
  if tp + fp:
    print(f"  转人工精确率 {tp/(tp+fp)*100:.1f}%   召回率 {tp/(tp+fn)*100 if tp+fn else 0:.1f}%")

  if args.out:
    json.dump({"file": os.path.basename(args.path), "n": n, "accuracy": round(acc, 1),
               "ci": _wilson(ok, n), "threshold": THRESHOLD,
               "confusion": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
               "rows": rows}, open(args.out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"\n明细已写入 {args.out}")


if __name__ == "__main__":
  main()
