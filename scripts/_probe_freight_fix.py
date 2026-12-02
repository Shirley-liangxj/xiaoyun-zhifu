"""临时探针：验证换货运费口径修复后的实际问答效果。"""
import os
import sys
import time

BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

from app.agent.agent_loop import run_agent_turn  # noqa: E402
from app.database import SessionLocal  # noqa: E402

QUESTIONS = [
    "非质量问题换货运费谁承担",
    "换货运费谁出啊",
    "你们有运费险吗",
    "尺码不合适换货运费怎么算",
    "质量问题退货谁出运费",
]

db = SessionLocal()
try:
    for q in QUESTIONS:
        t0 = time.perf_counter()
        r = run_agent_turn(db, 1, q, None, "运费口径验证")
        ms = int((time.perf_counter() - t0) * 1000)
        flags = []
        if r.get("need_human"):
            flags.append("转人工")
        ans = (r.get("answer") or "").replace("\n", " ")
        print(f"\nQ: {q}")
        print(f"A: {ans}")
        print(f"   置信 {r.get('confidence')} | {ms}ms | {' '.join(flags) or '直答'}")
        print(f"   召回: {[s.get('title') for s in (r.get('sources') or [])]}")
finally:
    db.close()
