# -*- coding: utf-8 -*-
"""RAG 评测 0% 诊断：环境 vs 逻辑。只读，不写库。"""
import json
import sys
import traceback

sys.path.insert(0, "/app")

print("=" * 60)
print("[1] embedding 是否可用")
print("=" * 60)
try:
    from app.services.embedding import embedding_service
    v = embedding_service.embed_text("退货需要自己付运费吗")
    print("OK dim=", len(v), "前3值=", [round(x, 4) for x in v[:3]])
except Exception as e:
    print("FAIL", type(e).__name__, str(e)[:400])

print()
print("=" * 60)
print("[2] 向量索引文件状态")
print("=" * 60)
import os
d = "/app/data/faiss"
try:
    for f in sorted(os.listdir(d)):
        print(f"  {f}  {os.path.getsize(os.path.join(d, f))} bytes")
    mp = os.path.join(d, "company_1.meta.json")
    if os.path.exists(mp):
        m = json.load(open(mp, encoding="utf-8"))
        print("  company_1 块数:", len(m))
        if m:
            print("  首块标题:", m[0].get("title"), "| 文本前40:", str(m[0].get("text"))[:40].replace("\n", " "))
    else:
        print("  ⚠ company_1.meta.json 不存在")
except Exception as e:
    print("FAIL", type(e).__name__, str(e)[:300])

print()
print("=" * 60)
print("[3] search_knowledge 实际召回")
print("=" * 60)
try:
    from app.services.rag import search_knowledge
    for q in ["退货需要自己付运费吗", "超过7天还能退吗", "我165cm 55kg 穿什么码"]:
        try:
            rs = search_knowledge(1, q, top_k=3)
            print(f"Q: {q}")
            print(f"   hits={len(rs)}")
            for r in rs:
                print("   -", r.get("title"), "| score=", round(r.get("score") or 0, 4),
                      "| retrieval=", r.get("retrieval"))
        except Exception as e:
            print(f"Q: {q} -> EXC {type(e).__name__}: {str(e)[:200]}")
except Exception as e:
    print("import FAIL", type(e).__name__, str(e)[:300])

print()
print("=" * 60)
print("[4] 评测运行器取数逻辑（前 40 行关键片段）")
print("=" * 60)
try:
    import inspect
    from app.services import eval_runner
    src = inspect.getsource(eval_runner.run_rag_eval) if hasattr(eval_runner, "run_rag_eval") else ""
    if not src:
        # 找主函数名
        fns = [n for n, o in inspect.getmembers(eval_runner, inspect.isfunction)]
        print("可用函数:", fns)
    print(src[:2500])
except Exception as e:
    print("FAIL", type(e).__name__, str(e)[:300])
