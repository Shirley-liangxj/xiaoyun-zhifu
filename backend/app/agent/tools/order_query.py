"""订单查询工具 — 本地 mock，面试如实声明为演示数据"""
from __future__ import annotations

import json
import re
from pathlib import Path

ORDERS_PATH = Path(__file__).resolve().parents[2] / "data" / "orders_demo.json"


def _load_orders() -> list[dict]:
  if not ORDERS_PATH.exists():
    return []
  with open(ORDERS_PATH, encoding="utf-8") as f:
    data = json.load(f)
  return data if isinstance(data, list) else data.get("orders", [])


def extract_order_id(message: str) -> str | None:
  m = re.search(r"(DEMO-\d{3,}|SF\d+|ZT\d+|YT\d+)", message, re.I)
  return m.group(1).upper() if m else None


# 演示环境里「没有身份」的昵称：这类会话无法做归属校验，不拦，否则正常演示也会被挡。
_ANON_NAMES = {"", "访客", "匿名", "anonymous", "买家", "用户"}


def _owner_mismatch(order: dict, customer_name: str | None) -> bool:
  """订单归属校验：单子是不是这个买家的。

  为什么要有这一层：订单号是公开可报的，只按单号返回金额/状态，
  等于任何人报一个别人的单号就能查到别人买了什么、花了多少钱。
  真实电商的订单接口一定带「当前登录用户」做归属过滤，演示环境用昵称代替。
  """
  hint = (order.get("customer_hint") or "").strip()
  name = (customer_name or "").strip()
  if not hint or name.lower() in _ANON_NAMES:
    return False
  return not (hint in name or name in hint)


def _find_order(order_id: str | None) -> dict | None:
  oid = (order_id or "").strip().upper()
  if not oid:
    return None
  for o in _load_orders():
    if (o.get("order_id") or "").upper() == oid or (o.get("tracking_no") or "").upper() == oid:
      return o
  return None


def query_order(
  message: str,
  order_id: str | None = None,
  fallback_to_first: bool = True,
  customer_name: str | None = None,
) -> dict:
  """查演示订单。返回统一工具结构。

  fallback_to_first:
    True  —— 未点名单号时返回第一条演示订单（保留原有演示效果）
    False —— 未点名单号时返回 need_order_id 提示，交给模型向用户追问
  无论哪种情况，兜底返回都会在 result 里标 fallback_used=True，
  便于改造后的 function calling 循环识别「这不是用户真正问的那单」。

  customer_name:
    当前买家昵称。用于订单归属校验——单号是买家随口就能报的东西，
    不校验归属等于允许查别人的订单。昵称为空/访客时不做校验（演示环境无从判断身份）。
  """
  orders = _load_orders()
  oid = (order_id or extract_order_id(message) or "").upper()
  found = None
  if oid:
    for o in orders:
      if o.get("order_id", "").upper() == oid or o.get("tracking_no", "").upper() == oid:
        found = o
        break

  # 归属校验必须发生在返回任何字段之前：金额、商品、物流都算隐私。
  if found and _owner_mismatch(found, customer_name):
    return {
      "ok": False,
      "source": "demo_mock",
      "needs_human": False,
      "needs_clarification": True,
      "error_code": "owner_mismatch",
      "result": {"order_id": found.get("order_id"), "owner_mismatch": True, "demo": True},
      "summary": (
        "订单归属校验未通过：该订单不属于当前买家。"
        "禁止透露商品、金额、物流、状态等任何字段，需人工核实身份后再受理。"
      ),
      "buyer_text": "这笔订单我这边没查到在您名下，方便提供一下下单手机号后四位吗？我帮您核实。",
    }

  fallback_used = False
  if not found and orders and fallback_to_first:
    # 未点名单号时返回默认演示单，并标明是演示
    found = orders[0]
    fallback_used = True

  if not found:
    need_order_id = not oid
    return {
      "ok": False,
      "source": "demo_mock",
      "needs_human": False,
      "needs_clarification": True,
      "result": {
        "message": "未找到演示订单，请提供 DEMO-1001 等演示单号",
        "need_order_id": need_order_id,
        "missing_fields": ["order_id"] if need_order_id else [],
        "demo": True,
      },
      "summary": (
        "未识别到订单号，无法查询。请用户提供订单号（演示单号如 DEMO-1001）。"
        if not oid
        else "未找到该演示订单，请核对单号（演示单号如 DEMO-1001）。"
      ),
    }

  summary = (
    f"【演示数据】订单 {found['order_id']}｜{found['product']}｜"
    f"状态：{found['status']}｜{found.get('express', '')} {found.get('tracking_no', '')}｜"
    f"{found.get('logistics', '')}"
  )
  return {
    "ok": True,
    "source": "demo_mock",
    "needs_human": False,
    "result": {**found, "fallback_used": fallback_used, "demo": True},
    "summary": summary,
  }
