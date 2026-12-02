"""探针：GLM-4-Flash 流式 + function calling 是否可用，以及耗时构成（2026-11-06）

只回答三个问题，不猜：
1. stream=true 时首 token 多久到（决定流式改造的真实收益）
2. stream=true + tools 时，tool_calls 是否以 delta 形式下发、能否解析
3. 一次典型「政策咨询」问句，非流式全链路耗时拆成 embedding / FC 决策 / 终答生成三段

跑法：cd backend && D:/python/python.exe ../scripts/_probe_stream.py
"""
import json
import sys
import time

import httpx

sys.path.insert(0, ".")
from app.core.config import settings  # noqa: E402

BASE = settings.LLM_BASE_URL
KEY = settings.LLM_API_KEY
MODEL = settings.LLM_MODEL

MESSAGES = [
  {"role": "system", "content": "你是服饰电商售后客服助手，可用工具查政策。"},
  {"role": "user", "content": "退货需要自己付运费吗？"},
]

TOOLS = [{
  "type": "function",
  "function": {
    "name": "search_policy",
    "description": "检索售后政策知识库",
    "parameters": {
      "type": "object",
      "properties": {"query": {"type": "string", "description": "检索词"}},
      "required": ["query"],
    },
  },
}]


def non_stream(tools=None, label=""):
  t0 = time.perf_counter()
  payload = {"model": MODEL, "messages": MESSAGES, "temperature": 0}
  if tools:
    payload["tools"] = tools
  with httpx.Client(timeout=60) as c:
    r = c.post(f"{BASE}/chat/completions", headers={"Authorization": f"Bearer {KEY}"}, json=payload)
    r.raise_for_status()
    d = r.json()
  dt = time.perf_counter() - t0
  msg = d["choices"][0]["message"]
  print(f"[非流式{label}] 总耗时 {dt:.2f}s  tool_calls={len(msg.get('tool_calls') or [])}  "
        f"content长度={len(msg.get('content') or '')}")
  return dt, msg


def stream(tools=None, label="", quiet=False):
  t0 = time.perf_counter()
  first = None
  text = ""
  tool_calls = {}
  payload = {"model": MODEL, "messages": MESSAGES, "temperature": 0, "stream": True}
  if tools:
    payload["tools"] = tools
  with httpx.Client(timeout=60) as c:
    with c.stream("POST", f"{BASE}/chat/completions",
                  headers={"Authorization": f"Bearer {KEY}"}, json=payload) as r:
      r.raise_for_status()
      for line in r.iter_lines():
        if not line or not line.startswith("data:"):
          continue
        raw = line[5:].strip()
        if raw == "[DONE]":
          break
        try:
          chunk = json.loads(raw)
        except json.JSONDecodeError:
          continue
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        if delta.get("content"):
          if first is None:
            first = time.perf_counter() - t0
          text += delta["content"]
        for tc in delta.get("tool_calls") or []:
          idx = tc.get("index", 0)
          slot = tool_calls.setdefault(idx, {"name": "", "arguments": ""})
          fn = tc.get("function") or {}
          if fn.get("name"):
            slot["name"] += fn["name"]
          if fn.get("arguments"):
            slot["arguments"] += fn["arguments"]
  total = time.perf_counter() - t0
  if not quiet:
    print(f"[流式{label}] 首token {first if first is None else round(first,2)}s  总耗时 {total:.2f}s  "
          f"文本长度={len(text)}  tool_calls={[v['name'] for v in tool_calls.values()]}")
  return first, total, text, tool_calls


def embed(text):
  t0 = time.perf_counter()
  with httpx.Client(timeout=30) as c:
    r = c.post(f"{BASE}/embeddings", headers={"Authorization": f"Bearer {KEY}"},
               json={"model": settings.EMBEDDING_MODEL, "input": [text]})
    r.raise_for_status()
  return time.perf_counter() - t0


print("=" * 60)
print(f"模型 {MODEL}  接口 {BASE}")
print("=" * 60)

print("\n--- 1. embedding 单条耗时 ---")
for i in range(3):
  print(f"  第{i+1}次 {embed('退货需要自己付运费吗') * 1000:.0f} ms")

print("\n--- 2. 非流式 FC 决策（带 tools，模型会调 search_policy）---")
non_stream(TOOLS, "FC决策")

print("\n--- 3. 流式 + tools（关键：能否同时拿到 tool_calls delta）---")
first, total, text, tcs = stream(TOOLS, "带tools")
for k, v in tcs.items():
  print(f"  tool_calls[{k}] name={v['name']} args={v['arguments'][:80]}")

print("\n--- 4. 纯生成（不带 tools，模拟拿到资料后出终答）---")
GEN_MSGS = [
  {"role": "system", "content": "你是服饰电商售后客服。只依据资料回答，150 字内，语气亲切。"},
  {"role": "user", "content": "## 政策资料\n运费规则：非质量问题退货，来回运费由买家承担；质量问题由本店承担来回运费。\n\n## 客户问题\n退货需要自己付运费吗？\n\n请回答："},
]
MESSAGES_BAK = MESSAGES[:]
MESSAGES[:] = GEN_MSGS
non_stream(None, "终答")
stream(None, "终答")
MESSAGES[:] = MESSAGES_BAK
