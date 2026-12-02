# -*- coding: utf-8 -*-
"""线上容器内诊断：检索是否可用、embedding 是否被熔断。"""
from app.services.rag import search_knowledge
from app.services.embedding import embedding_service as E

q = "满多少钱包邮"
try:
    s = search_knowledge(1, q, top_k=3)
    print("search N =", len(s))
    for x in s:
        print("   ", x.get("title"), round(x.get("score", 0), 3))
except Exception as e:
    print("SEARCH ERR", type(e).__name__, e)

print("dim =", getattr(E, "dim", None), "| style =", getattr(E, "style", None))
try:
    print("status =", E.status() if hasattr(E, "status") else "n/a")
except Exception as e:
    print("status err", e)

try:
    v = E.embed_texts([q])
    print("embed ok:", len(v), "x", len(v[0]) if v else 0)
except Exception as e:
    print("EMBED ERR", type(e).__name__, e)

try:
    vs = search_knowledge(1, q, top_k=3, force_keyword=True)
    print("keyword fallback N =", len(vs))
    for x in vs:
        print("   ", x.get("title"), round(x.get("score", 0), 3))
except Exception as e:
    print("KW ERR", type(e).__name__, e)
