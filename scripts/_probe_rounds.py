"""探针：逐轮 LLM 耗时（判定流式收益到底被谁吃掉了）"""
import sys
import time

sys.path.insert(0, ".")

from app.database import SessionLocal  # noqa: E402
from app.services import llm as llm_mod  # noqa: E402
from app.agent.agent_loop import run_agent_turn  # noqa: E402

LOG = []
_orig_complete = llm_mod.LLMService.complete
_orig_stream = llm_mod.LLMService.stream_complete


def complete(self, messages, **kw):
  t0 = time.perf_counter()
  r = _orig_complete(self, messages, **kw)
  LOG.append(("nonstream", round(time.perf_counter() - t0, 2),
              len(r.tool_calls), r.usage.get("prompt_tokens"), r.usage.get("completion_tokens")))
  return r


def stream(self, messages, **kw):
  t0 = time.perf_counter()
  marks = {}

  def cb(piece):
    if "first" not in marks:
      marks["first"] = (time.perf_counter() - t0) * 1000

  kw["on_delta"] = cb
  r = _orig_stream(self, messages, **kw)
  LOG.append(("stream", round(time.perf_counter() - t0, 2), len(r.tool_calls),
              r.usage.get("prompt_tokens"), r.usage.get("completion_tokens"),
              f"first_token={marks.get('first') and round(marks['first'])}ms"))
  return r


llm_mod.LLMService.complete = complete
llm_mod.LLMService.stream_complete = stream

db = SessionLocal()
for q in ["退货需要自己付运费吗", "能换货吗", "165cm 55kg 穿什么码"]:
  LOG.clear()
  t0 = time.perf_counter()
  r = run_agent_turn(db, 1, q, None, "轮次探针", on_delta=lambda t: None)
  print(f"\n【{q}】总 {time.perf_counter() - t0:.2f}s  need_human={r['need_human']}")
  for row in LOG:
    print("   ", row)
db.close()
