# -*- coding: utf-8 -*-
"""打印评测运行器关键函数源码 + 单题试跑，定位 0% 的来源。只读。"""
import inspect
import sys

sys.path.insert(0, "/app")

from app.services import eval_runner as E

for name in ["search_with_embedding", "_calc_confidence", "_keyword_coverage_ok", "_actual_behavior", "_predict_transfer"]:
    fn = getattr(E, name, None)
    if not fn:
        print(f"--- {name}: 不存在")
        continue
    print("=" * 60)
    print(f"--- {name} ---")
    print("=" * 60)
    try:
        print(inspect.getsource(fn))
    except Exception as e:
        print("err", e)

print("=" * 60)
print("--- run_evaluation 的关键片段（检索/置信度/判定） ---")
print("=" * 60)
try:
    src = inspect.getsource(E.run_evaluation)
    for i, line in enumerate(src.splitlines()):
        if any(k in line for k in ["search_with_embedding", "confidence", "retrieved", "keyword", "hit", "sources", "阈值", "embed"]):
            print(f"{i:>4}| {line}")
except Exception as e:
    print("err", e)

print()
print("=" * 60)
print("--- 单题试跑：看检索与置信度实际值 ---")
print("=" * 60)
try:
    qs = E.load_questions()
    print("题目数:", len(qs))
    q = qs[0]
    print("首题:", str(q)[:300])
    try:
        rs = E.search_with_embedding(1, q.get("question", ""), top_k=3)
        print("search_with_embedding ->", type(rs).__name__, "len=", len(rs) if hasattr(rs, "__len__") else "?")
        if isinstance(rs, list) and rs:
            for r in rs[:3]:
                print("   ", str(r)[:180])
    except Exception as e:
        print("search_with_embedding EXC:", type(e).__name__, str(e)[:300])
    try:
        print("_calc_confidence ->", E._calc_confidence(rs) if 'rs' in dir() else "skip")
    except Exception as e:
        print("_calc_confidence EXC:", type(e).__name__, str(e)[:300])
except Exception as e:
    print("试跑失败:", type(e).__name__, str(e)[:300])
