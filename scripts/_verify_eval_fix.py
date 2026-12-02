# -*- coding: utf-8 -*-
"""修复后验证：跑完整评测，确认指标不再是一片 0。"""
import sys, time
sys.path.insert(0, "/app")

from app.services.embedding import embedding_service
from app.services.eval_runner import run_evaluation, load_questions

qs = load_questions()
print("题数:", len(qs))

# 1) 批量向量化（分批）是否通
t0 = time.time()
try:
    v = embedding_service.embed_batch([q["question"] for q in qs])
    print(f"[embed_batch] OK {len(v)} 条，用时 {time.time()-t0:.1f}s，维度 {len(v[0])}")
except Exception as e:
    print("[embed_batch] FAIL", type(e).__name__, str(e)[:300])
    sys.exit(1)

# 2) 完整评测
t0 = time.time()
r = run_evaluation(1)
print(f"\n[run_evaluation] 用时 {time.time()-t0:.1f}s")
print("degraded:", r.get("degraded"), "| embed_error:", r.get("embed_error"))
print("total:", r.get("total"))
print("检索命中率:", r.get("retrieval_hit_rate"), "%")
print("关键词覆盖达标率:", r.get("keyword_coverage_rate"), "%")
print("转人工判断准确率:", r.get("transfer_judgment_accuracy"), "%")
print("转人工准确率(应转中):", r.get("transfer_accuracy_rate"), "%")
print("平均置信度:", r.get("avg_confidence"), "| 高置信率:", r.get("high_confidence_rate"), "%")
print("混淆矩阵:", r.get("confusion_matrix"))
print("\n分层前 4 类:")
for c in (r.get("category_stats") or [])[:4]:
    print("  ", c)

print("\n前 3 题明细:")
for it in (r.get("results") or [])[:3]:
    print("  ", it.get("question"), "| retrieved=", it.get("retrieved"),
          "| conf=", it.get("confidence"), "| top=", it.get("top_source"),
          "| actual=", it.get("actual_behavior"), "| expected=", it.get("expected_behavior"))
