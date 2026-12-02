"""探针：run_agent_turn 端到端耗时拆解（2026-11-06）

目的：把「首字 6.9s」拆成可归因的几段，而不是猜。
分别统计 embedding / 每次 LLM / 每次工具 的耗时。
"""
import sys
import time
from collections import defaultdict

sys.path.insert(0, ".")

from app.database import SessionLocal  # noqa: E402
from app.services import embedding as emb_mod  # noqa: E402
from app.services import llm as llm_mod  # noqa: E402
from app.agent.agent_loop import run_agent_turn  # noqa: E402

SPEND = defaultdict(list)


def wrap_embed():
  orig_batch = emb_mod.EmbeddingService.embed_batch

  def batch(self, texts):
    t0 = time.perf_counter()
    try:
      return orig_batch(self, texts)
    finally:
      SPEND["embedding"].append(time.perf_counter() - t0)

  emb_mod.EmbeddingService.embed_batch = batch


def wrap_llm():
  orig = llm_mod.LLMService.complete

  def complete(self, messages, **kw):
    t0 = time.perf_counter()
    try:
      return orig(self, messages, **kw)
    finally:
      SPEND["llm"].append(time.perf_counter() - t0)

  llm_mod.LLMService.complete = complete


QUESTIONS = [
  "退货需要自己付运费吗",
  "超过7天还能退吗",
  "165cm 55kg 穿什么码",
  "DEMO-1002 退款能退多少",
]

wrap_embed()
wrap_llm()

for q in QUESTIONS:
  SPEND.clear()
  db = SessionLocal()
  t0 = time.perf_counter()
  try:
    r = run_agent_turn(db, 1, q, None, "探针")
    total = time.perf_counter() - t0
    print(f"\n【{q}】总 {total:.2f}s  need_human={r['need_human']}")
    print(f"  LLM  {len(SPEND['llm'])} 次: {[round(x,2) for x in SPEND['llm']]}  合计 {sum(SPEND['llm']):.2f}s")
    print(f"  EMB  {len(SPEND['embedding'])} 次: {[round(x,2) for x in SPEND['embedding']]}  合计 {sum(SPEND['embedding']):.2f}s")
    other = total - sum(SPEND["llm"]) - sum(SPEND["embedding"])
    print(f"  其它 {other:.2f}s")
    print(f"  答: {(r['answer'] or '')[:70]}")
  except Exception as e:
    print(f"\n【{q}】失败: {type(e).__name__}: {e}")
  finally:
    db.close()
