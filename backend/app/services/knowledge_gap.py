"""知识缺口服务 - 记录与处理未命中问题"""
import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import KnowledgeGap

# 疑似测试/噪音输入：不进入知识缺口（公开买家端任何人可访问，必须防灌水）
_TEST_QUESTION_PATTERNS = (
  re.compile(r"^第\s*\d+\s*条"),
  re.compile(r"测试消息|测试一下|功能测试|压测|test message", re.IGNORECASE),
)
_MIN_QUESTION_LEN = 2


def _is_test_question(question: str) -> bool:
  q = (question or "").strip()
  if len(q) < _MIN_QUESTION_LEN:
    return True
  return any(p.search(q) for p in _TEST_QUESTION_PATTERNS)


def _normalize(question: str) -> str:
  """归一化比较键：去空白/标点、小写，避免「生气？」和「生气」分成两条缺口。"""
  return re.sub(r"[\s，。？！?!.,'\"“”‘’、：:；;~～·]+", "", (question or "")).lower()


def resolution_outcome(*, indexed: bool) -> dict[str, object]:
  """把索引结果映射为可对外承诺的缺口状态。"""
  return {"status": "resolved", "ok": True} if indexed else {"status": "pending", "ok": False}


def record_knowledge_gap(
  db: Session,
  company_id: int,
  question: str,
  confidence: float,
  threshold: float = 0.4,
) -> KnowledgeGap | None:
  """
  当置信度低于阈值或无检索结果时，记录知识缺口。
  同一问题（归一化后相同）累加 hit_count；测试/噪音输入直接丢弃。
  """
  if confidence >= threshold:
    return None
  if _is_test_question(question):
    return None

  norm = _normalize(question)
  candidates = db.query(KnowledgeGap).filter(
    KnowledgeGap.company_id == company_id,
    KnowledgeGap.status == "pending",
  ).all()
  existing = next((g for g in candidates if _normalize(g.question) == norm), None)

  if existing:
    existing.hit_count += 1
    existing.last_seen_at = datetime.utcnow()
    existing.last_confidence = confidence
    db.commit()
    db.refresh(existing)
    return existing

  gap = KnowledgeGap(
    company_id=company_id,
    question=question.strip(),
    last_confidence=confidence,
  )
  db.add(gap)
  db.commit()
  db.refresh(gap)
  return gap
