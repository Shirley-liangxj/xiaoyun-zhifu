# -*- coding: utf-8 -*-
"""验证 embed_batch 是否为 0% 根因。只读。"""
import sys
sys.path.insert(0, "/app")

from app.services.embedding import embedding_service
from app.services import eval_runner as E

qs = E.load_questions()
texts = [q["question"] for q in qs]
print("题目数:", len(texts))

print("\n[1] 批量 98 条一起 embed_batch")
try:
    v = embedding_service.embed_batch(texts)
    print("OK 返回条数:", len(v), "维度:", len(v[0]) if v else 0)
except Exception as e:
    print("FAIL", type(e).__name__, "|", str(e)[:500])

print("\n[2] 分批测试 3 / 16 / 32 / 64 / 65")
for n in (3, 16, 32, 64, 65):
    try:
        v = embedding_service.embed_batch(texts[:n])
        print(f"  {n} 条 -> OK ({len(v)} 条)")
    except Exception as e:
        print(f"  {n} 条 -> FAIL {type(e).__name__}: {str(e)[:220]}")

print("\n[3] embed_batch 实现")
import inspect
try:
    print(inspect.getsource(embedding_service.embed_batch)[:1500])
except Exception as e:
    print("err", e)
