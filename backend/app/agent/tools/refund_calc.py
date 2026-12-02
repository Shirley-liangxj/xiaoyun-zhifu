"""退款试算 — 纯规则，执行必须 HITL，绝不自动打款"""
from __future__ import annotations

import re

from app.agent.tools.order_query import _load_orders, _find_order, _owner_mismatch


def _fill_from_order(order_id: str | None, amount, days):
  """有单号时用订单系统里的金额/签收天数补全，避免让买家重复报数。"""
  if not order_id or (amount is not None and days is not None):
    return amount, days
  try:
    for o in _load_orders():
      if (o.get("order_id") or "").upper() == order_id.strip().upper():
        if amount is None:
          amount = o.get("amount")
        if days is None:
          days = o.get("days_since_purchase")
        break
  except Exception:
    pass
  return amount, days


def _parse_amount_and_days(message: str) -> tuple[float | None, int | None]:
  amount = None
  days = None
  m_amt = re.search(r"(\d+(?:\.\d+)?)\s*元", message)
  if m_amt:
    amount = float(m_amt.group(1))
  m_day = re.search(r"第?\s*(\d+)\s*天", message)
  if m_day:
    days = int(m_day.group(1))
  return amount, days


def calc_refund(
  message: str,
  amount: float | None = None,
  days_since_purchase: int | None = None,
  order_id: str | None = None,
  customer_name: str | None = None,
) -> dict:
  """
  规则（演示）：
  - ≤7 天且未声明已穿着：可全额试算
  - 8–15 天：试算 80%
  - >15 天：建议转人工，试算 0
  返回 needs_human=True，禁止自动执行。

  customer_name: 当前买家昵称，用于订单归属校验。
  归属不符时必须先拒：否则任何人报一个别人的单号 + 自己编的金额，
  就能拿到「建议退款 ¥xxx」的试算结论。
  """
  parsed_amount, parsed_days = _parse_amount_and_days(message)
  amt = amount if amount is not None else parsed_amount
  days = days_since_purchase if days_since_purchase is not None else parsed_days

  order = _find_order(order_id) if order_id else None
  if order and _owner_mismatch(order, customer_name):
    return {
      "ok": False,
      "source": "demo_rule",
      "needs_human": False,
      "needs_clarification": True,
      "error_code": "owner_mismatch",
      "result": {
        "order_id": order_id,
        "owner_mismatch": True,
        "auto_execute": False,
        "demo": True,
      },
      "summary": (
        "退款试算被拒：订单归属校验未通过，该单不属于当前买家。"
        "禁止试算、禁止透露金额，需人工核实身份。"
      ),
      "buyer_text": "这笔订单我这边没查到在您名下，方便提供一下下单手机号后四位吗？我帮您核实。",
    }

  amt, days = _fill_from_order(order_id, amt, days)
  missing_fields = []
  if not order_id:
    missing_fields.append("order_id")
  if amt is None:
    missing_fields.append("order_amount")
  if days is None:
    missing_fields.append("days_since_purchase")
  if missing_fields:
    labels = {
      "order_id": "订单号",
      "order_amount": "订单金额",
      "days_since_purchase": "签收后的天数",
    }
    return {
      "ok": False,
      "source": "demo_rule",
      "needs_human": False,
      "needs_clarification": True,
      "result": {
        "missing_fields": missing_fields,
        "auto_execute": False,
        "demo": True,
      },
      "summary": "请补充" + "、".join(labels[field] for field in missing_fields) + "，我再为您进行退款试算。",
      "buyer_text": "方便把订单号发给我吗？我这边帮您查一下具体情况～",
    }

  worn = bool(re.search(r"穿过|穿了|沾了|污损", message))
  if worn:
    refund = 0.0
    reason = "疑似已穿着/污损，演示规则下不自动退款，需人工核实"
    eligible = False
    buyer_text = (
      "这种情况（已穿着或有污损）需要售后同事核实一下才能确定能不能退，"
      "我帮您转接人工客服处理哈。"
    )
  elif days <= 7:
    refund = round(amt, 2)
    reason = "签收后 7 天内（演示规则）可全额退款试算"
    eligible = True
    buyer_text = (
      f"已经帮您核对好了：订单 {order_id} 金额 ¥{amt:.2f}，签收第 {days} 天，"
      f"在 7 天无理由范围内，可以全额退款 ¥{refund:.2f}。需要我帮您提交退货申请吗？"
    )
  elif days <= 15:
    refund = round(amt * 0.8, 2)
    reason = "第 8–15 天（演示规则）按 80% 试算"
    eligible = True
    buyer_text = (
      f"已经帮您核对好了：订单 {order_id} 已签收第 {days} 天，超过 7 天无理由期限，"
      f"按售后规则可退 80%，即 ¥{refund:.2f}。需要我帮您提交申请吗？"
    )
  else:
    refund = 0.0
    reason = "超过 15 天（演示规则）需人工审核，试算为 0"
    eligible = False
    buyer_text = (
      f"订单 {order_id} 已签收第 {days} 天，超过了自助退货期限，"
      "我帮您转接售后客服核实一下有没有特殊处理方式，好吗？"
    )

  summary = (
    f"【演示试算】订单金额 ¥{amt:.2f}，购后第 {days} 天 → 建议退款 ¥{refund:.2f}。"
    f"{reason}。退款不会自动执行，需人工确认。"
  )
  return {
    "ok": True,
    "source": "demo_rule",
    "needs_human": True,
    "result": {
      "order_id": order_id,
      "order_amount": amt,
      "days_since_purchase": days,
      "refund_amount": refund,
      "eligible": eligible,
      "reason": reason,
      "auto_execute": False,
      "demo": True,
      # 买家可见话术（不含规则/试算/演示等内部措辞）
      "buyer_text": buyer_text,
    },
    "summary": summary,
    "buyer_text": buyer_text,
  }
