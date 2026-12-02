"""本地探针：跑真实 98 题检索，输出 avg_score 分布，用来确认阈值 0.6 的落点。

不写库、不改文件，只调用 embedding + FAISS 检索（成本约 4 次 embed 请求）。
跑法：cd D:/xiaoyun/backend && D:/python/python.exe ../scripts/_probe_score_dist.py
"""
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / "backend" / ".env")

from app.services.embedding import embedding_service  # noqa: E402
import app.services.embedding as _emb  # noqa: E402

# 本地探针单独收窄批次：智谱免费档并发/QPS 较紧，32 条一批容易 429
_emb._EMBED_BATCH_LIMIT = 8
_emb._EMBED_BATCH_INTERVAL = 2.5

from app.services.eval_runner import load_questions  # noqa: E402
from app.services.rag import search_with_embedding  # noqa: E402

COMPANY_ID = int(os.environ.get("DEFAULT_COMPANY_ID", "1"))
qs = load_questions()
print(f"题量 {len(qs)}")
embs = embedding_service.embed_batch([q["question"] for q in qs])
print(f"向量完成 {len(embs)} 条")

rows = []
for i, q in enumerate(qs):
  src = search_with_embedding(COMPANY_ID, embs[i], top_k=3)
  tops = [s["score"] for s in src[:3]]
  avg = sum(tops) / len(tops) if tops else 0.0
  conf_new = round(min(max(0.15 + avg * 0.85, 0.05), 0.95), 2)
  text = " ".join(s["text"] for s in src)
  kws = q.get("expected_keywords", [])
  cov = (sum(1 for k in kws if k in text) / len(kws)) if kws else None
  rows.append({
    "id": q["id"], "cat": q.get("category", ""), "exp": q.get("expected_behavior", "answer"),
    "top": tops[0] if tops else 0.0, "avg": avg, "conf": conf_new, "cov": cov,
  })

print(f"\n{'id':>3} {'类别':<6} {'期望':<13} {'top':>5} {'avg':>5} {'新conf':>6} {'覆盖':>5} 判定")
wrong = []
for r in rows:
  act = "transfer" if r["conf"] < 0.6 else "answer"
  ok = act == r["exp"]
  if not ok:
    wrong.append(r)
  cov_s = "-" if r["cov"] is None else f"{r['cov']:.2f}"
  print(f"{r['id']:>3} {r['cat']:<6} {r['exp']:<13} {r['top']:.3f} {r['avg']:.3f} "
        f"{r['conf']:>6.2f} {cov_s:>5} {act}{'' if ok else '  <<< 判错'}")

print("\n=== avg_score 按期望分组 ===")
buckets = defaultdict(list)
for r in rows:
  buckets[r["exp"]].append(r["avg"])
for k, v in buckets.items():
  v = sorted(v)
  print(f"  {k:<14} n={len(v):>3}  min={v[0]:.3f} p50={v[len(v) // 2]:.3f} max={v[-1]:.3f}")

print(f"\n判错 {len(wrong)} 题：")
for r in wrong:
  print(f"  #{r['id']} {r['cat']} exp={r['exp']} avg={r['avg']:.3f} conf={r['conf']:.2f} cov={r['cov']}")
