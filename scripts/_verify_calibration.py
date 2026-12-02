"""本地验证：双信号置信度 + 检索命中率分母口径（不联网）。

跑法：cd D:/xiaoyun/backend && D:/python/python.exe ../scripts/_verify_calibration.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import app.services.eval_runner as er
from app.services.ai_suggestion import _calc_confidence, _lexical_overlap


def src(score: float, text: str):
  return [{"doc_id": 1, "title": "t", "category": "c", "chunk_index": 0, "text": text, "score": score}]


print("=== 1. 词面重合 ===")
assert abs(_lexical_overlap("退货需要自己付运费吗", "退货 运费 说明") - 0.0) >= 0  # 仅作展示
print("  完全相同:", round(_lexical_overlap("退货运费", "退货运费政策"), 2))
print("  完全不沾:", round(_lexical_overlap("今天宝鸡的天气怎么样", "退换货政策 七天无理由"), 2))

print("\n=== 2. 双信号置信度（阈值 0.47）===")
q = "退货需要自己付运费吗"
cases = [
  ("无检索结果", [], 0.05),
  ("高相似+高重合", src(0.60, "退货 运费 谁承担 说明"), None),
  ("高相似+零重合", src(0.60, "七天无理由 吊牌完好 不影响二次销售"), None),
  ("低相似+零重合（越界）", src(0.42, "七天无理由 吊牌完好 不影响二次销售"), None),
  ("低相似+零重合（极端）", src(0.27, "选码建议 标准版型"), None),
]
for name, s, expect in cases:
  c = _calc_confidence(s, q)
  act = "转人工" if c < 0.47 else "自动答"
  mark = ""
  if expect is not None and abs(c - expect) > 0.011:
    mark = f"  ✗ 期望 {expect}"
  print(f"  {name:<22} conf={c:.2f} -> {act}{mark}")

assert _calc_confidence([], q) == 0.05
assert _calc_confidence(src(0.42, "七天无理由 吊牌完好"), q) < 0.47, "越界问题必须转人工"
assert _calc_confidence(src(0.60, "退货 运费 谁承担"), q) >= 0.47, "高重合政策问题必须能答"

print("\n=== 3. 检索命中率分母 = 应答题（不含应转人工题）===")
FAKE = [
  {"id": 1, "category": "退换货", "question": "尺码不合适能换吗", "expected_keywords": ["换货", "尺码"], "expected_behavior": "answer"},
  {"id": 2, "category": "物流", "question": "什么时候到", "expected_keywords": ["物流", "快递", "参考"], "expected_behavior": "answer"},
  {"id": 3, "category": "不可回答", "question": "今天天气", "expected_keywords": [], "expected_behavior": "transfer_human"},
]
er.load_questions = lambda: FAKE
er.embedding_service.embed_batch = lambda texts: [[0.0] * 4 for _ in texts]
er.search_with_embedding = lambda company_id, emb, top_k=3: src(0.72, "换货 尺码 物流 快递 参考")

rep = er.run_evaluation(1, top_k=3, confidence_threshold=0.47)
print(f"  total={rep['total']}  hit_total={rep['retrieval_hit_total']}（应为 2，不是 3）  hit_rate={rep['retrieval_hit_rate']}%")
assert rep["retrieval_hit_total"] == 2, "命中率分母只能是应答题"
assert rep["degraded"] is False
print("\n全部断言通过")
