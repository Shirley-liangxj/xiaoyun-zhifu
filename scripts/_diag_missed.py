# -*- coding: utf-8 -*-
"""修复后：列出漏转的 10 题，判断是产品问题还是评测集标注问题。只读。"""
import sys
sys.path.insert(0, "/app")
from app.services.eval_runner import run_evaluation

r = run_evaluation(1)
missed = [x for x in r["results"] if x.get("expected_behavior") == "transfer_human" and x.get("actual_behavior") == "answer"]
print(f"应转未转：{len(missed)} 题\n")
for i, x in enumerate(missed, 1):
    print(f"{i}. [{x.get('category')}] {x.get('question')}")
    print(f"   conf={x.get('confidence')} top={x.get('top_source')} top_score={round(x.get('top_score') or 0,3)}")

print("\n--- 各分类应答题的误转（应为 0）---")
ft = [x for x in r["results"] if x.get("expected_behavior") == "answer" and x.get("actual_behavior") == "transfer_human"]
print("误转:", len(ft))
for x in ft[:5]:
    print("  ", x.get("question"), x.get("confidence"))
