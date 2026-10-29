"""坐席审核状态机与审计记录。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Conversation, HumanReviewAction, HumanReviewEvent, Message


REVIEW_DECISIONS = {"approved", "rejected", "need_more_info"}

# 待买家确认的审核单超时时长：超时未确认自动作废，
# 避免历史测试/未完成流程的「退款建议待审核」卡片永远挂在会话里
PENDING_BUYER_TTL_HOURS = 24


def expire_stale_pending_buyer(db: Session, *, company_id: int) -> int:
  """把超过 TTL 的 pending_buyer 审核单批量置为 expired，返回作废数量。"""
  cutoff = datetime.utcnow() - timedelta(hours=PENDING_BUYER_TTL_HOURS)
  stale = db.query(HumanReviewAction).filter(
    HumanReviewAction.company_id == company_id,
    HumanReviewAction.status == "pending_buyer",
    HumanReviewAction.created_at < cutoff,
  ).all()
  for action in stale:
    add_review_event(
      db,
      action,
      from_status=action.status,
      to_status="expired",
      actor_type="system",
      note=f"超过 {PENDING_BUYER_TTL_HOURS} 小时买家未确认，自动作废",
    )
    action.status = "expired"
    action.resolved_at = datetime.utcnow()
  if stale:
    db.commit()
  return len(stale)


def active_refund_action(db: Session, *, company_id: int, conversation_id: int) -> HumanReviewAction | None:
  """同一会话中进行中的退货审核单（待买家确认或待坐席审核）。

  参照 Medusa 的约束：同一笔退货流程同时只允许一个活跃请求，
  防止买家重复点击「申请退货」造成重复审核卡。
  """
  return db.query(HumanReviewAction).filter(
    HumanReviewAction.company_id == company_id,
    HumanReviewAction.conversation_id == conversation_id,
    HumanReviewAction.action == "refund_review",
    HumanReviewAction.status.in_(["pending_buyer", "waiting_review"]),
  ).first()


def add_review_event(
  db: Session,
  action: HumanReviewAction,
  *,
  from_status: str,
  to_status: str,
  actor_type: str,
  actor_id: int | None = None,
  note: str = "",
) -> HumanReviewEvent:
  event = HumanReviewEvent(
    action_id=action.id,
    company_id=action.company_id,
    conversation_id=action.conversation_id,
    from_status=from_status,
    to_status=to_status,
    actor_type=actor_type,
    actor_id=actor_id,
    note=note,
  )
  db.add(event)
  return event


def list_review_actions(
  db: Session,
  *,
  company_id: int,
  conversation_id: int | None = None,
  status_filter: str | None = None,
) -> list[HumanReviewAction]:
  query = db.query(HumanReviewAction).filter(HumanReviewAction.company_id == company_id)
  if conversation_id is not None:
    query = query.filter(HumanReviewAction.conversation_id == conversation_id)
  if status_filter:
    query = query.filter(HumanReviewAction.status == status_filter)
  return query.order_by(HumanReviewAction.created_at.desc()).all()


def decide_review_action(
  db: Session,
  *,
  company_id: int,
  conversation_id: int,
  review_id: str,
  reviewer_id: int,
  decision: str,
  note: str = "",
) -> HumanReviewAction:
  if decision not in REVIEW_DECISIONS:
    raise ValueError("审核结果必须是 approved、rejected 或 need_more_info")

  action = db.query(HumanReviewAction).filter(
    HumanReviewAction.id == review_id,
    HumanReviewAction.company_id == company_id,
    HumanReviewAction.conversation_id == conversation_id,
  ).first()
  if not action:
    raise ValueError("审核单不存在或不属于当前会话")
  if action.status != "waiting_review":
    raise ValueError("该审核单已完成审核或尚未由买家确认")

  conv = db.query(Conversation).filter(
    Conversation.id == conversation_id,
    Conversation.company_id == company_id,
  ).first()
  if not conv:
    raise ValueError("会话不存在")

  from_status = action.status
  action.status = decision
  action.reviewer_id = reviewer_id
  action.reviewed_at = datetime.utcnow()
  action.resolved_at = action.reviewed_at
  action.review_note = note.strip()
  add_review_event(
    db,
    action,
    from_status=from_status,
    to_status=decision,
    actor_type="agent",
    actor_id=reviewer_id,
    note=action.review_note,
  )

  try:
    payload = json.loads(action.payload or "{}")
  except json.JSONDecodeError:
    payload = {}
  amount = payload.get("refund_amount", 0)
  order_id = payload.get("order_id", "未提供")
  # 买家看到的是客服话术（role="agent" 买家端可见）；
  # 「演示/审核单/未打款」等内部语义写进 meta.internal_note 只给坐席看
  refund_card = {
    "type": "refund_status",
    "order_id": order_id,
    "amount": amount,
  }
  if decision == "approved":
    content = (
      "好消息！您的退货申请已经通过审核啦，"
      "退款会按您原来的支付方式退回，一般 1-3 个工作日内到账，请注意查收。"
      "还有其他问题随时找我～"
    )
    refund_card["status"] = "退款中（预计 1-3 个工作日到账）"
    internal_note = f"审核通过：订单 {order_id} 退款 ¥{amount}（演示：仅记录结果，未执行真实打款）"
    conv.status = "active"
  elif decision == "rejected":
    reason = (action.review_note or "").strip() or "未满足退货条件"
    content = (
      f"很抱歉，这次没能帮您通过退货审核，原因是：{reason}。"
      "您还可以选择：① 在「我的订单」里申请换货；"
      "② 补充照片等凭证后重新申请退货；③ 回复「转人工」由客服一对一帮您处理。"
    )
    refund_card["status"] = "未通过审核"
    internal_note = f"审核驳回：订单 {order_id} 退款 ¥{amount}，原因：{reason}"
    conv.status = "active"
  else:
    content = "为了让售后同事帮您准确处理，还需要您补充一点信息。"
    if action.review_note:
      content += f"麻烦补充一下：{action.review_note}。"
    refund_card["status"] = "待补充材料"
    internal_note = f"需补充信息：订单 {order_id}，需补充：{action.review_note or '未填写'}"
    conv.status = "waiting_human"

  db.add(Message(
    conversation_id=conv.id,
    sender_id=reviewer_id,
    role="agent",
    content=content,
    is_sent=True,
    meta=json.dumps(
      {"internal_note": internal_note, "card": refund_card},
      ensure_ascii=False,
    ),
  ))
  db.commit()
  db.refresh(action)
  return action
