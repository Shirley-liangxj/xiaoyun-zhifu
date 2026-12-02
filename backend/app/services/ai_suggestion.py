"""AI 回复建议服务 - RAG 检索 + LLM 生成 + 置信度评分"""
from __future__ import annotations

import json
import re
from typing import Optional

from sqlalchemy.orm import Session

from app.models import Conversation, Message
from app.services import numeric_guard
from app.services.errors import ExternalServiceError
from app.services.llm import llm_service
from app.services.rag import search_knowledge

# 系统提示词
SYSTEM_PROMPT = """你是一名专业的服饰电商售后客服助手。请根据提供的知识库参考资料和对话历史，为客户问题生成简洁、专业、友好的回复建议。

要求：
1. 回复语气亲切专业，适合服饰电商场景
2. 优先依据知识库参考资料回答，不要编造政策
3. 如果参考资料不足以回答，诚实说明需要进一步核实
4. 回复控制在 150 字以内
5. 只输出回复内容本身，不要加前缀或解释"""


def _build_context(sources: list[dict]) -> str:
  """将 RAG 检索结果格式化为参考资料文本"""
  if not sources:
    return "（暂无相关知识库参考资料）"
  parts = []
  for i, s in enumerate(sources, 1):
    parts.append(f"[{i}] 《{s['title']}》（{s['category']}）\n{s['text']}")
  return "\n\n".join(parts)


def _build_history(messages: list[Message], limit: int = 10) -> str:
  """将最近对话历史格式化为文本"""
  recent = [m for m in messages if m.role in ("customer", "agent")][-limit:]
  if not recent:
    return "（暂无对话历史）"
  role_map = {"customer": "客户", "agent": "坐席"}
  lines = [f"{role_map.get(m.role, m.role)}：{m.content}" for m in recent]
  return "\n".join(lines)


_PUNCT_RE = re.compile(r"[^\u4e00-\u9fa5a-zA-Z0-9]")


def _bigrams(text: str) -> set[str]:
  """中文按二元字组切分；英文/数字整段保留。用于词面重合度计算。"""
  s = _PUNCT_RE.sub("", text or "")
  return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) > 1 else set()


def _lexical_overlap(question: str, text: str) -> float:
  """问题被检索片段覆盖的词面比例（0~1）。不需要标注，运行时可算。"""
  qb = _bigrams(question)
  if not qb:
    return 0.0
  return len(qb & _bigrams(text)) / len(qb)


def _calc_confidence(sources: list[dict], question: str = "") -> float:
  """
  基于 RAG 检索结果计算置信度（0~1）。双信号：向量相似度 + 词面重合。

  为什么不是单一相似度：本知识库的 embedding 相似度整体压缩（应答题 top1 仅
  0.44~0.60，越界题 0.40~0.47），两簇严重重叠，任何单一阈值都无法分开——
  实测单用相似度，最好也只能做到误转 18 / 漏转 2（应答题 76、应转题 22）。
  加词面重合后（越界问题与政策文本几乎零重合），同一评测集降到误转 5 / 漏转 2。

  公式：
    evidence   = 0.7 × top1 相似度 + 0.3 × top-3 内最大词面重合
    confidence = 0.15 + evidence × 0.85（夹在 0.05~0.95）
  阈值 0.47 是在 98 题带标注回归集上标定的（不是拍的）。

  历史问题（2026-11-05 修正）：原式 0.4 + avg×0.55 基数 0.4，把 top_score
  仅 0.40~0.47 的越界问题抬到 0.61~0.65，越过 0.6 阈值被硬答，造成漏转 10 题。
  """
  if not sources:
    return 0.05
  top1 = float(sources[0]["score"])
  overlap = 0.0
  if question:
    overlap = max(_lexical_overlap(question, s.get("text", "")) for s in sources[:3])
  evidence = 0.7 * top1 + 0.3 * overlap
  confidence = 0.15 + evidence * 0.85
  return round(min(max(confidence, 0.05), 0.95), 2)


def generate_suggestion(
  db: Session,
  conversation: Conversation,
  customer_message: str,
) -> Message:
  """
  为客户消息生成 AI 回复建议：
  1. RAG 检索知识库
  2. 构建 prompt 调用 GLM-4-Flash
  3. 计算置信度
  4. 保存 ai_suggestion 消息
  """
  # RAG 检索
  try:
    sources = search_knowledge(conversation.company_id, customer_message, top_k=3)
  except Exception:
    sources = []

  confidence = _calc_confidence(sources, customer_message)

  # 获取对话历史
  all_messages = db.query(Message).filter(
    Message.conversation_id == conversation.id
  ).order_by(Message.created_at.asc()).all()

  context = _build_context(sources)
  history = _build_history(all_messages)

  # 构建 LLM 请求
  user_prompt = f"""## 知识库参考资料
{context}

## 对话历史
{history}

## 客户最新问题
{customer_message}

请生成回复建议："""

  try:
    reply = llm_service.chat([
      {"role": "system", "content": SYSTEM_PROMPT},
      {"role": "user", "content": user_prompt},
    ])
  except ValueError:
    reply = "（AI 服务未配置，请在 .env 中设置 LLM_API_KEY 后重试）"
    confidence = 0.0
  except ExternalServiceError as e:
    reply = f"（AI 服务暂时不可用：{e}）"
    confidence = 0.0

  # ---- 事实锚点守卫（2026-11-02）----
  # 与买家端不同：这里有人在看，所以不降级替换内容，只打标让人核对。
  # 这叫分级代理——自动发送的路径要拦死，有人复核的路径只需提示。
  guard_meta = None
  try:
    guard = numeric_guard.check(reply, context, customer_message)
    if not guard.passed:
      detail = "；".join(v.detail for v in guard.violations[:2])
      reply = f"【需核对：{detail}】\n{reply}"
      confidence = min(confidence, 0.3)
    guard_meta = guard.as_dict()
  except Exception:  # 守卫本身不能把主链路拖挂
    guard_meta = {"error": "guard_failed"}

  # 来源溯源 JSON
  sources_json = json.dumps([
    {"doc_id": s["doc_id"], "title": s["title"], "category": s["category"], "score": s["score"]}
    for s in sources
  ], ensure_ascii=False)

  suggestion = Message(
    conversation_id=conversation.id,
    role="ai_suggestion",
    content=reply.strip(),
    confidence=confidence,
    sources=sources_json,
    is_sent=False,
    suggestion_status="pending",
    meta=json.dumps(guard_meta, ensure_ascii=False) if guard_meta else None,
  )
  db.add(suggestion)
  db.commit()
  db.refresh(suggestion)
  return suggestion
