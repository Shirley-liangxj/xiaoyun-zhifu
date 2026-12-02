"""一键切换到火山方舟（豆包）：对话模型 + 向量模型一起换。

为什么写成脚本而不是手改 .env：
  换 embedding 服务商有三个隐性坑，手改一定会踩其中一个——
  1) 维度变了（智谱 2048 → 豆包 2560），旧 FAISS 索引直接作废，必须重建，
     否则查询时报「d == self.d」断言错，接口 500，日志还看不出根因；
  2) 豆包对话模型的 tool_calls 格式要实测，不能假设和智谱一致；
  3) key 填错时 .env 已经被改坏，线上直接不可用。

  所以顺序是「先验证、再落盘、后重建」，任何一步失败都不动 .env。

用法：
  python scripts/switch_to_doubao.py --ark-key <ARK_API_KEY>
  python scripts/switch_to_doubao.py --ark-key xxx --dry-run      # 只验证不改文件
  python scripts/switch_to_doubao.py --ark-key xxx --chat-model doubao-seed-1-6-251015
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
ENV_PATH = os.path.join(BACKEND, ".env")
PY = sys.executable

ARK_BASE = "https://ark.cn-beijing.volces.com/api/v3"

# 豆包对话模型候选，按「会调工具 + 快 + 便宜」排序，逐个探测，第一个通的就用：
#   flash / lite / mini = 轻量快模型，客服短问答够用
#   pro = 最强但贵 5~20 倍、首字更慢，客服场景用不上
# 为什么要列一堆：方舟模型上线/下线很快（用户控制台里最新已经是 Seed-2.1-lite），
# 写死一个 ID 必然出现"我给的用不了"。逐个试，哪个通用哪个，并把结果写进 .env。
CHAT_CANDIDATES = [
  "doubao-seed-1-6-flash-250828",
  "doubao-seed-2-0-mini-260428",
  "doubao-seed-2-0-lite-260428",
  "doubao-seed-2-1-lite",
  "doubao-seed-2-1-lite-260428",
  "doubao-seed-2-1-lite-260628",
  "doubao-seed-1-6-251015",
  "doubao-seed-2-1-turbo-260628",
]
# 文本向量候选：doubao-embedding（2560 维，4K 上下文）
#              doubao-embedding-large（4096 维）
EMBED_CANDIDATES = ["doubao-embedding", "doubao-embedding-large"]


def _h(msg: str):
  print(msg, flush=True)


def discover_models(key: str) -> tuple[list[str], list[str]]:
  """从方舟 /models 接口取真实可用的模型 ID，按我们场景排好序。

  为什么要走接口而不是写死名单（2026-11-06 实测教训）：
    我原以为文本向量模型叫 `doubao-embedding`，实际接口里根本没有这个名字，
    真实可用的是 `doubao-embedding-large-text-250515` 这类带日期后缀的 ID。
    写死名单的结果就是 404，而且看起来像"未开通"，很容易误判。
    直接问接口要清单，以后模型更新也不用改代码。

  排序原则（客服场景）：
    对话 → 轻量快模型（flash/lite/mini）优先，pro 最后（贵且首字慢）
    向量 → 支持纯文本 /embeddings 的优先，large 再优先
  """
  try:
    r = httpx.get(f"{ARK_BASE}/models", headers={"Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    data = r.json().get("data") or []
  except Exception as e:  # noqa: BLE001
    _h(f"  ⚠️ 拉取模型清单失败（{e}），改用内置候选")
    return list(CHAT_CANDIDATES), list(EMBED_CANDIDATES)

  chat, embed = [], []
  skip_kw = ("character", "router", "translation", "code", "seedream",
             "seedance", "seed3d", "hitem3d", "hyper3d")
  for m in data:
    mid = m.get("id") or ""
    apis = list((m.get("api_supported") or {}).keys())
    domain = m.get("domain") or ""
    # 注意：必须用「包含」而不是相等。多模态向量模型的 api_supported 是
    # ['embeddings/multimodal']，精确比对 'embeddings' 会把它漏掉，
    # 而它恰恰是这个账号唯一能用的向量模型。
    if any("embeddings" in a for a in apis):
      embed.append(mid)
    if "chat/completions" in apis and domain in ("LLM", "VLM", "") and not any(k in mid for k in skip_kw):
      chat.append(mid)

  def chat_rank(x: str) -> tuple:
    if any(k in x for k in ("flash", "lite", "mini")):
      tier = 0
    elif "turbo" in x:
      tier = 1
    elif "pro" in x:
      tier = 3
    else:
      tier = 2
    return (tier, x)

  def emb_rank(x: str) -> tuple:
    # 只支持 multimodal 的模型（如 doubao-embedding-vision-251215）优先——
    # 实测火山方舟这个账号下能用的就是它，text 版全部 404。
    return (0 if "vision" in x else 1, 0 if "large" in x else 1, 0 if "25" in x else 1, x)

  chat.sort(key=chat_rank)
  embed.sort(key=emb_rank)
  _h(f"  接口返回 {len(data)} 个模型；对话候选 {len(chat)} 个，向量候选 {len(embed)} 个")
  _h(f"  向量候选：{embed[:4]}")
  _h(f"  对话候选前三：{chat[:3]}")
  # 内置名单接在后面兜底（接口过滤太严时还能试到）
  return chat + [c for c in CHAT_CANDIDATES if c not in chat], embed + [
    c for c in EMBED_CANDIDATES if c not in embed
  ]


def probe_embedding(key: str, candidates: list[str] | None = None) -> tuple[str, int, str]:
  """探测向量模型：返回 (可用模型名, 真实维度, 接口形态)。

  两种形态都要试（2026-11-06 实测）：
    openai      → POST /embeddings，data 是数组，可批量
    multimodal  → POST /embeddings/multimodal，data 是对象，一次一个向量
  火山方舟的这个账号里，文本向量模型全部 404，只有多模态向量
  doubao-embedding-vision-251215 能用，而它**只认 multimodal 端点**。
  所以必须两轮都试，否则会误判成"账号没开通"。

  维度不写死——以接口返回为准（不同版本 2048 / 2560 / 4096 都有）。
  """
  cands = candidates or EMBED_CANDIDATES
  for style, path, body_fn, parse in (
    ("openai", "/embeddings",
     lambda m: {"model": m, "input": ["退货需要自己付运费吗", "七天无理由怎么算"]},
     lambda d: [len(x["embedding"]) for x in (d.get("data") or [])]),
    ("multimodal", "/embeddings/multimodal",
     lambda m: {"model": m, "input": [{"type": "text", "text": "退货需要自己付运费吗"}]},
     lambda d: [len((d.get("data") or {}).get("embedding") or [])]),
  ):
    for model in cands:
      try:
        t0 = time.perf_counter()
        r = httpx.post(
          f"{ARK_BASE}{path}",
          headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
          json=body_fn(model),
          timeout=40,
        )
        dt = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
          continue
        dims = [d for d in parse(r.json()) if d]
        if not dims:
          continue
        _h(f"  ✓ [{style}] {model}: {dims[0]} 维，{dt:.0f}ms，"
           f"返回 {len(dims)} 个向量，用量 {(r.json().get('usage') or {}).get('total_tokens')}")
        return model, dims[0], style
      except Exception:  # noqa: BLE001
        continue
  raise SystemExit(
    "向量模型全部探测失败（两种端点都试过了）。\n"
    "  说明这个账号还没放开任何向量模型。请到控制台「开通管理」→ 切到「向量模型」标签页"
    "→ 点「一键开通所有模型」，确认右侧变成「关闭服务」后重跑。"
  )


def probe_chat(key: str, preferred: str | None = None,
               candidates: list[str] | None = None) -> str:
  """探测对话模型：逐个试候选，第一个真能调通（且带 tool_calls）的就用。

  不能只看能不能聊天——我们的 agent 全靠 tool_calls 决定查政策还是查订单，
  工具调用一旦不兼容，整个 agent 会退化成"凭常识答"，而表面上看起来一切正常。

  返回最终选中的模型 ID。
  """
  tools = [{
    "type": "function",
    "function": {
      "name": "search_policy",
      "description": "检索店铺售后政策知识库",
      "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "检索关键词"}},
        "required": ["query"],
      },
    },
  }]
  candidates = ([preferred] if preferred else []) + (candidates or CHAT_CANDIDATES)
  not_opened, other_err = [], []
  fallback_ok = None  # 能对话但没调工具的

  for model in candidates:
    try:
      t0 = time.perf_counter()
      r = httpx.post(
        f"{ARK_BASE}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
          "model": model,
          "messages": [
            {"role": "system", "content": "遇到售后政策问题必须调用 search_policy 查资料，不要凭常识回答。"},
            {"role": "user", "content": "退货需要自己付运费吗"},
          ],
          "tools": tools,
          "temperature": 0,
          "thinking": {"type": "disabled"},
        },
        timeout=60,
      )
      dt = (time.perf_counter() - t0) * 1000
      if r.status_code != 200:
        body = r.text[:200]
        low = body.lower()
        if ("not activated" in low or "modelnotopen" in low
            or "do not have access" in low or "未开通" in body):
          not_opened.append(model)
        else:
          other_err.append(f"{model} → HTTP {r.status_code}: {body}")
        print(f"  ✗ {model}: HTTP {r.status_code}", flush=True)
        continue
      msg = r.json()["choices"][0]["message"]
      calls = msg.get("tool_calls") or []
      names = [c["function"]["name"] for c in calls]
      if calls:
        print(f"  ✓ {model}: {dt:.0f}ms，tool_calls={names}", flush=True)
        return model
      # 能聊但没调工具：记下来当兜底，继续看别的候选
      print(f"  △ {model}: {dt:.0f}ms 能对话但没调工具，暂存为兜底", flush=True)
      if fallback_ok is None:
        fallback_ok = model
    except Exception as e:  # noqa: BLE001
      other_err.append(f"{model} → {e}")
      print(f"  ✗ {model}: {e}", flush=True)

  if fallback_ok:
    print(f"  ⚠️ 选兜底模型 {fallback_ok}：能对话但不会主动调工具，"
          f"agent 会退化成凭常识答。建议在控制台开通 doubao-seed-1-6-flash 再重跑。", flush=True)
    return fallback_ok

  hint = ""
  if not_opened and not other_err:
    hint = ("\n看起来模型都还没开通 → 去控制台「开通管理」页，点右上角「一键开通所有模型」，"
            "等状态变成「已开通」再重跑本脚本。")
  raise SystemExit("对话模型全部探测失败：\n  " + "\n  ".join(not_opened + other_err) + hint)


def patch_env(values: dict[str, str]) -> None:
  """就地改 .env，保留注释与无关项（不整份重写）。"""
  lines = []
  if os.path.exists(ENV_PATH):
    lines = open(ENV_PATH, encoding="utf-8").read().splitlines()
  seen = set()
  out = []
  for ln in lines:
    key = ln.split("=", 1)[0].strip() if "=" in ln and not ln.strip().startswith("#") else None
    if key in values:
      out.append(f"{key}={values[key]}")
      seen.add(key)
    else:
      out.append(ln)
  for k, v in values.items():
    if k not in seen:
      out.append(f"{k}={v}")
  open(ENV_PATH, "w", encoding="utf-8").write("\n".join(out) + "\n")


def rebuild_index() -> None:
  """新进程里重建索引（settings 在 import 时就固化了，当前进程读不到新 .env）。"""
  code = (
    "import sys; sys.path.insert(0,'.'); "
    "from app.database import SessionLocal; "
    "from app.services.rag import rebuild_company_index; "
    "db=SessionLocal(); "
    "n=rebuild_company_index(db, 1); "
    "db.close(); "
    "print('重建完成，成功索引文档数:', n)"
  )
  r = subprocess.run([PY, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=600)
  _h(r.stdout.strip() or r.stderr.strip()[-800:])
  if r.returncode != 0:
    raise SystemExit("索引重建失败，见上面的报错。")


def smoke() -> None:
  """重建后必须冒烟：只验证"能不能检索到"，不验证答案质量。

  注意：不能把 try/except 塞进 `python -c "a; b; try:"` 这种一行字符串里，
  分号后面接不了复合语句，会直接 SyntaxError（踩过一次）。
  """
  code = "\n".join([
    "import sys; sys.path.insert(0, '.')",
    "from app.services.embedding import embedding_service",
    "from app.services.rag import search_knowledge",
    "v = embedding_service.embed_text('测试')",
    "print('embedding 可用，维度', len(v))",
    "for q in ['退货需要自己付运费吗', '满多少钱包邮', '尺码怎么选']:",
    "    s = search_knowledge(1, q, top_k=3)",
    "    print(q, '->', [(x['title'], round(x['score'], 3)) for x in s])",
  ])
  r = subprocess.run([PY, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=300)
  _h(r.stdout.strip() or r.stderr.strip()[-800:])


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--ark-key", required=True, help="火山方舟 API Key")
  ap.add_argument("--chat-model", default=None,
                  help="指定对话模型 ID；不填则自动在候选里挑第一个能调通工具的")
  ap.add_argument("--chat-only", action="store_true",
                  help="只切对话模型，不动向量模型与索引（向量还没开通时用这个先跑起来）")
  ap.add_argument("--dry-run", action="store_true", help="只验证，不写 .env、不重建")
  args = ap.parse_args()

  key = args.ark_key.strip()
  if not key:
    raise SystemExit("API Key 为空")

  if args.chat_only:
    _h("① 拉取可用模型清单，探测对话模型")
    chat_cands, _ = discover_models(key)
    chat_model = probe_chat(key, args.chat_model, chat_cands)
    if args.dry_run:
      _h("\n[dry-run] 未改动任何文件。")
      return
    _h(f"\n② 备份 .env，只写对话三项（向量配置保持不变）")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if os.path.exists(ENV_PATH):
      bak = f"{ENV_PATH}.bak_{stamp}"
      shutil.copy2(ENV_PATH, bak)
      _h(f"  已备份：{bak}")
    patch_env({"LLM_API_KEY": key, "LLM_BASE_URL": ARK_BASE, "LLM_MODEL": chat_model})
    _h(f"  已写入：LLM_MODEL={chat_model}（EMBEDDING_* 未动）")
    _h("\n完成。向量模型开通后再跑不带 --chat-only 的完整切换。")
    return

  _h("① 拉取可用模型清单，再探测向量模型（维度以接口返回为准，不写死）")
  chat_cands, embed_cands = discover_models(key)
  embed_model, dim, embed_style = probe_embedding(key, embed_cands)

  _h("\n② 探测对话模型与 function calling")
  chat_model = probe_chat(key, args.chat_model, chat_cands)

  if args.dry_run:
    _h("\n[dry-run] 验证通过，未改动任何文件。")
    return

  _h("\n③ 备份 .env 并写入新配置")
  stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
  if os.path.exists(ENV_PATH):
    bak = f"{ENV_PATH}.bak_{stamp}"
    shutil.copy2(ENV_PATH, bak)
    _h(f"  已备份：{bak}")
  patch_env({
    "LLM_API_KEY": key,
    "LLM_BASE_URL": ARK_BASE,
    "LLM_MODEL": chat_model,
    "EMBEDDING_API_KEY": key,
    "EMBEDDING_BASE_URL": ARK_BASE,
    "EMBEDDING_MODEL": embed_model,
    "EMBEDDING_DIM": str(dim),
    "EMBEDDING_API_STYLE": embed_style,
  })
  _h(f"  已写入：LLM_MODEL={chat_model} / EMBEDDING_MODEL={embed_model} / EMBEDDING_DIM={dim} / EMBEDDING_API_STYLE={embed_style}")

  _h("\n④ 清空旧索引并重建（旧索引是 2048 维，不重建会直接报维度错）")
  for f in ("company_1.index", "company_1.meta.json", "company_3.index", "company_3.meta.json"):
    p = os.path.join(BACKEND, "data", f)
    if os.path.exists(p):
      os.remove(p)
      _h(f"  已删除旧索引：{f}")
  # 熔断状态也清掉，否则新配置下仍会因旧熔断继续走词面兜底
  st = os.path.join(BACKEND, "data", "embed_state.json")
  if os.path.exists(st):
    os.remove(st)
    _h("  已清除 embedding 熔断状态")
  rebuild_index()

  _h("\n⑤ 冒烟：确认向量检索真的回来了")
  smoke()

  _h("\n完成。回滚方式：把 .env.bak_%s 复制回 .env，再删掉 data/company_*.index 重建。" % stamp)


if __name__ == "__main__":
  main()
