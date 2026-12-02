"""验证：规则前置会不会改变模型原本的工具选择（零行为改变才准启用）

方法：对 is_policy_consult() 命中的题，跑真实 run_agent_turn，
      记录模型实际调用的工具。若 100% 都是 search_policy，
      说明前置只是「替模型做了一个它一定会做的决定」，属于纯加速，不改行为。
"""
import json
import sys
import time
from collections import Counter

sys.path.insert(0, ".")

from app.agent.agent_loop import run_agent_turn  # noqa: E402
from app.agent.policy_router import is_policy_consult  # noqa: E402
from app.database import SessionLocal  # noqa: E402

questions = json.load(open("../eval/questions.json", encoding="utf-8"))["questions"]
targets = [q for q in questions if is_policy_consult(q["question"])]
print(f"待验证 {len(targets)} 题\n")

db = SessionLocal()
same, diff = [], []
for q in targets:
  t0 = time.perf_counter()
  try:
    r = run_agent_turn(db, 1, q["question"], None, "前置验证")
    tools = r.get("intent") or ""
    dt = time.perf_counter() - t0
    if tools == "search_policy":
      same.append(q["id"])
    else:
      diff.append((q["id"], tools, q["question"], (r.get("answer") or "")[:40]))
    print(f"  #{q['id']:<3} {tools:<18} {dt:.1f}s  {q['question'][:30]}")
  except Exception as e:  # noqa: BLE001
    diff.append((q["id"], f"EXC {e}", q["question"], ""))
    print(f"  #{q['id']:<3} 异常 {e}")

db.close()
print(f"\n=== 与模型一致（search_policy）{len(same)} 题 ===")
print(same)
print(f"\n=== 不一致 {len(diff)} 题 ===")
for row in diff:
  print(" ", row)
