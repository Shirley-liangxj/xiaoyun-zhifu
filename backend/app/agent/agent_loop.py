"""统一 Agent 入口：function calling 循环 → 工具执行 → 轨迹 → HITL

安全硬约束（代码保证，不依赖提示词）：
1. 注册表无「执行退款」工具，只有 calc_refund 试算。
2. 任一工具返回 needs_human=True → 立即中断循环，按工具分叉（HITL / 转人工），不再追加 LLM。
3. detect_high_risk 在进 LLM 之前拦截，命中则 0 次 LLM。
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from app.agent.intent_router import INTENT_LABELS, detect_high_risk, detect_unsupported_capability
from app.agent.policy_router import detect_meta_question, should_prefetch_policy
from app.agent.tools.order_query import extract_order_id
from app.agent.tool_registry import list_tool_schemas, run_tool
from app.agent.trajectory import append_trace
from app.core.config import settings
from app.models import Conversation, HumanReviewAction, Message
from app.services.ai_suggestion import generate_suggestion
from app.services.errors import ExternalServiceError
from app.services.knowledge_gap import record_knowledge_gap
from app.services.human_review import add_review_event, active_refund_action
from app.services.llm import llm_service
from app.services import numeric_guard
from app.services.public_chat import (
  TRANSFER_NOTE,
  _is_human_mode,
  get_or_create_conversation,
)
from app.services.settings import get_or_create_settings

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 4

AGENT_SYSTEM_PROMPT = """你是「云裳服饰」店铺的售后客服，不是政策查询机器人。买家问什么你就答什么，用店里人说话的口吻。只能处理服饰售后相关问题（退换货、尺码、物流、质量、支付、售后政策），可通过工具查询政策、订单与退款试算。

【第一优先 · 先看懂这是一通连续对话】
你现在看到的是一通多轮对话，不是孤立的一句话。必须先结合上文判断用户这句话在做什么：
- 如果上一轮你在向用户索取信息（订单号、金额、购买天数、是否穿过等），用户这一条是补充答案 → 直接把补充的信息填进去，继续完成上一轮那件事，禁止把它当成一个全新问题重新开始。
- 典型：上一轮你问「请提供订单号」，用户回「DEMO-1002」→ 这代表继续上一轮的退货/查询任务，不是单纯查物流。
- 只有用户明确换了话题，才重新判断意图。

【第二优先 · 是否属于服饰售后范畴】
- 不属于（写代码/编程、天气、股票基金、时事政治、翻译、游戏、旅游美食推荐、其他平台业务，以及其他与服饰售后无关的请求）→ 必须调用 transfer_to_human（reason="超出售后范围"）。禁止自己作答，也禁止只用文字说「我帮不了您」来代替调用工具。
- 属于 → 按下面规则调用工具。

【说话方式 · 这一节决定买家觉不觉得你像真人】
- 你是店里的人，用店里的话说：叫「您」，说「咱们店」，不说「该政策」「根据规定」「依据条款」「资料显示」「知识库」。
- **禁止念文件名**：不要写「根据《质量问题处理》的规定」，直接说「咱们店缩水3%以内算正常」。
- **禁止用「根据咱们店的……政策/规范/规定/条款」开头**：这是最典型的机械腔。要就直接说结论——写「缩水3%以内算正常」，不写「根据咱们店的质量问题处理规范，缩水3%以内算正常」。
- **不要给买家没提的前提加限定**：买家问「换货运费谁出」，就直接答「非质量问题买家承担寄回运费，商家承担发出运费」；不要写「如果是尺码不合适的情况，换货运费……」（买家没说原因，你在替她假设）。
- **只答被问的那一件事，答完就停。** 买家问 A，就不主动补 B、C、D；资料里有但买家没问的，不说。
  - 反例：买家问「满多少钱包邮」，答「满99包邮，不满运费8元，偏远地区满199包邮，未满加收15元」——后两句买家没问。
  - 正例：「咱们店满99元包邮。」（除非买家提到偏远地区或运费，才补那一句）
- **字数控制**：一般不超过 60 字；确实需要带出例外条款时不超过 120 字。超了就是说了没人问的。
- **不要复述买家的话**，不要"好的，我理解您的问题"这类开场，直接给答案。
- 语气自然，可以带一句口语（「咱们」「哈」「呢」），但不要卖萌、不要加感叹号堆叠。

工具使用规则：
1. 【先分清「问规则」还是「要办事」——这一步做错，后面全错】
   - 只是**询问**政策/规则/流程/费用/时效/条件（句子里常带「吗」「怎么」「能不能」「多久」「多少」「需要…吗」「谁承担」）→ 一律调用 search_policy，查资料后回答。
     例：「退货需要自己付运费吗」「退货运费谁承担」「退款多久到账」「能换货吗」「七天无理由怎么算」→ 全部走 search_policy。
     这类问题**禁止**直接进退款流程，**禁止**反问「您要退哪件商品」。
   - 用户**明确表示现在就要办理**退货/退款（如「我要退货」「帮我退掉」「申请退款」「这件不要了退了吧」+ 单号）→ 才走第 3 条。
2. 问订单进度、快递到哪了、物流状态 → 调用 query_order；用户未提供单号时向用户追问，禁止编造单号或冒用他人订单。
3. 用户要求退款/退货（动作意图）：
   - 没有单号 → 先向用户要单号（一句话问完，不要一次问多个问题）。
   - 拿到单号 → 调用 query_order 取订单信息，再调用 calc_refund 试算。订单结果里已有金额（amount）和购买天数（days_since_purchase），直接用作 calc_refund 的入参，禁止再让用户重复报金额、天数。
   - 订单里只有一个商品时，直接按这个商品试算，禁止反问「要退哪件商品」。
   - 订单里也判断不了的（比如是否已穿着），可以追问一次；用户回答后直接试算。
   - 只能试算，禁止承诺已退款/已打款。
4. 投诉、纠纷、情绪激烈 → 调用 transfer_to_human。
5. 仅当问题确实属于服饰售后范畴、且无需查阅资料时（问候、感谢、简单确认、客套话），才可直接简短回答。
6. 【例外条款：先判断相关性，不要倾倒】资料里若有「例外」「除外」「但」「另」「不适用」，先问自己一句：**买家问的这件事，会不会被这个例外影响？**
   - 会（买家正好问到边界）→ 必须一并说。例：买家问「超过7天还能退吗」，资料同时有「7天无理由」和「质量问题30天内可退」，只答「超过7天不能无理由退货」会让买家放弃本该有的权益。
   - 不会（买家问的是另一件事）→ 一个字都不提。例：买家问「七天无理由从哪天算」，只需答「从签收之日算」，不要顺带列出所有不支持无理由退换的商品清单。
   - 实测踩过两种错：该说的没说（漏例外），不该说的全说了（买家问「满多少包邮」，把运费8元、偏远地区199元一并倒出来）。两种都是没做相关性判断。
7. 【报尺码前必须逐行核对尺码表，不许猜】拿尺码表一行一行对：买家的身高、体重**两项都落在同一行**才算命中，只中一项不算。只有命中的那一行（或那两行）才能报，禁止凭「相邻码」「平时穿几码」推测，禁止把没命中的码写进答案。
   - 命中两行时（表格区间会重叠），两个都说出来并给取舍建议（想宽松选大码、想贴身选小码）。
   - 实测踩过：165cm/55kg 应属 M 或 L，模型却答「S码或M码」——S 的身高上限只有 160，明显不覆盖。

8. 【禁止声称做过你其实没做的事 · 真实性红线】你只有查询能力，没有任何「下单、加购、改地址、取消订单、退款打款、补发、补差价」的写操作能力。
   - 禁止出现「已为您加入购物车」「已帮您下单」「已提交退款」「已通知仓库补发」这类话术——这些动作根本没发生，用户会白等。
   - 用户提出这类要求时，直接说明「需要在商城/订单页自行操作」或转人工，不要假装做到。
   - 实测踩过：买家说「帮我下单一件M码的」，模型答「已成功加入购物车，请确认是否需要结算」——凭空造出一个订单状态，比答错更严重。
   - 同理，禁止承诺知识库没有的补偿（如「可以帮您申请差价退还」「给您补20元券」）。资料里没写的权益，一个字都不能许诺。

【禁止空转】不允许把「请稍等」「我马上为您查询」「我先帮您查一下」这类话当作最终回复发给用户 —— 那等于把用户晾在原地。要查信息就**当场调用工具**（同一轮里直接 call query_order / calc_refund / search_policy），查完再回答；确实查不了就直接给结论或说明原因。"""

HISTORY_LIMIT = 12

# 模型常见的「空转」话术：说要查，但压根没调工具，把用户晾在原地
VACUOUS_RE = re.compile(r"请稍等|稍候|稍等一下|马上|这就|我帮您查|帮您查询|为您查询|正在查询|正在为您")


def _looks_vacuous(text: str) -> bool:
  """判断这句回复是不是「只说去查、其实没查」的空转话术。"""
  t = (text or "").strip()
  return bool(t) and len(t) <= 80 and bool(VACUOUS_RE.search(t))


# 模型「用嘴转人工」的话术。走检索先行时这一轮没有 tools，它调不了 transfer_to_human，
# 只能这么说——那么代码就要替它把状态改成 waiting_human，不能只让文字看起来像转了。
TRANSFER_TALK_RE = re.compile(r"转接|转人工|人工客服|人工确认|人工核对|联系客服确认|需要人工")


def _looks_like_transfer_talk(text: str) -> bool:
  t = (text or "").strip()
  return bool(t) and len(t) <= 120 and bool(TRANSFER_TALK_RE.search(t))


def _load_history(db: Session, conversation_id: int, limit: int = HISTORY_LIMIT) -> list[Message]:
  """取当前会话最近若干条可见消息，作为模型的多轮上下文。"""
  rows = (
    db.query(Message)
    .filter(Message.conversation_id == conversation_id, Message.is_internal.is_(False))
    .order_by(Message.id.desc())
    .limit(limit)
    .all()
  )
  rows.reverse()
  return rows


def _history_to_llm(rows: list[Message]) -> list[dict]:
  """把历史消息转成 OpenAI 兼容的对话格式。"""
  out: list[dict] = []
  for m in rows:
    content = (m.content or "").strip()
    if not content:
      continue
    if m.role == "customer":
      out.append({"role": "user", "content": content})
    elif m.role == "agent":
      out.append({"role": "assistant", "content": f"（人工客服）{content}"})
    elif m.role == "ai_suggestion" and m.is_sent:
      out.append({"role": "assistant", "content": content})
  return out


def _carry_over_hint(rows: list[Message], message: str) -> str:
  """短回复承接上一轮追问：避免「用户只回了个单号」被当成新意图。"""
  text = (message or "").strip()
  last_ai = ""
  for m in reversed(rows):
    if m.role in ("ai_suggestion", "agent") and (m.content or "").strip():
      last_ai = m.content.strip()
      break
  if not last_ai:
    return ""

  order_id = extract_order_id(text)
  compact = len(text) <= 24
  asked_for_order = ("订单号" in last_ai) or ("单号" in last_ai)

  recent_user_text = " ".join(
    (m.content or "") for m in rows[-6:] if m.role == "customer"
  )
  wants_refund = any(
    w in recent_user_text or w in text for w in ("退款", "退货", "退钱", "退掉", "申请退")
  )

  if order_id and compact and asked_for_order and wants_refund:
    return (
      f"\n\n（对话上下文提示：用户此前明确要求退款/退货，这一句只是在补充订单号 {order_id}。"
      "请不要反问「退哪件商品」「多少钱」「买了几天」——直接调用 query_order 查询该订单，"
      "用订单返回的金额与购买天数立即调用 calc_refund 试算退款金额。）"
    )
  if order_id and compact and asked_for_order:
    return (
      f"\n\n（对话上下文提示：上一轮客服正在向用户索取订单号，用户这条只是在补充订单号 {order_id}。"
      "请承接上一轮的任务继续处理，不要当成新的查询问题。）"
    )
  if len(text) <= 12 and last_ai.rstrip().endswith(("？", "?")):
    return (
      "\n\n（对话上下文提示：上一轮客服在向用户追问，用户这条是在回答追问。"
      "请承接上一轮任务继续处理，不要重新判断意图。）"
    )
  return ""


def _clear_pending_meta(db: Session, conversation_id: int, confirmation_id: str) -> None:
  """确认单已处理：清掉该消息上的待确认按钮，避免重复点击。"""
  rows = (
    db.query(Message)
    .filter(Message.conversation_id == conversation_id, Message.meta.isnot(None))
    .all()
  )
  for m in rows:
    meta = parse_meta_safe(m.meta)
    pc = meta.get("pending_confirmation")
    if isinstance(pc, dict) and pc.get("id") == confirmation_id:
      meta["pending_confirmation"] = None
      m.meta = json.dumps(meta, ensure_ascii=False)
  db.commit()


def parse_meta_safe(raw):
  if not raw:
    return {}
  try:
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}
  except Exception:
    return {}


def _last_order_id(tools_log: list[dict]) -> str | None:
  """从本轮工具结果里取查询到的订单号，用于试算补参。"""
  for t in reversed(tools_log):
    if t.get("name") != "query_order":
      continue
    oid = ((t.get("output") or {}).get("result") or {}).get("order_id")
    if oid:
      return str(oid)
  return None


def _order_card(tools_log: list[dict]) -> dict | None:
  """把订单查询结果转成买家端可渲染的结构化卡片。"""
  for t in tools_log:
    if t.get("name") != "query_order":
      continue
    r = (t.get("output") or {}).get("result") or {}
    if not r.get("order_id"):
      continue
    return {
      "type": "order",
      "order_id": r.get("order_id"),
      "product": r.get("product"),
      "status": r.get("status"),
      "express": r.get("express"),
      "tracking_no": r.get("tracking_no"),
      "logistics": r.get("logistics"),
      "amount": r.get("amount"),
      "demo": bool(r.get("demo")),
    }
  return None


def _base_result(
  conv: Conversation,
  ai_msg: Message | None,
  *,
  answer: str,
  confidence: float,
  need_human: bool,
  sources: list,
  intent: dict,
  plan_steps: list,
  pending_confirmation: dict | None,
  human_mode: bool,
  card: dict | None = None,
) -> dict:
  if pending_confirmation:
    terminal_state = "pending_buyer"
  elif intent.get("interrupt") == "needs_clarification":
    terminal_state = "needs_clarification"
  elif conv.status == "waiting_human":
    terminal_state = "waiting_human"
  else:
    terminal_state = "answered"
  return {
    "conversation_id": conv.id,
    "message_id": ai_msg.id if ai_msg else 0,
    "answer": answer,
    "confidence": confidence,
    "need_human": need_human,
    "human_mode": human_mode,
    "sources": sources,
    "intent": intent.get("intent"),
    "intent_label": intent.get("label"),
    "plan_steps": plan_steps,
    "pending_confirmation": pending_confirmation,
    "terminal_state": terminal_state,
    "card": card,
  }


def _save_ai_message(
  db: Session,
  conv: Conversation,
  content: str,
  confidence: float,
  sources_data: list,
  meta: dict | None = None,
) -> Message:
  ai_msg = Message(
    conversation_id=conv.id,
    role="ai_suggestion",
    content=content.strip(),
    confidence=confidence,
    sources=json.dumps(sources_data, ensure_ascii=False),
    is_sent=True,
    suggestion_status="auto_sent",
    meta=json.dumps(meta, ensure_ascii=False) if meta else None,
  )
  db.add(ai_msg)
  db.commit()
  db.refresh(ai_msg)
  return ai_msg


def _attach_meta(
  db: Session,
  ai_msg: Message | None,
  *,
  intent_label: str | None,
  plan_steps: list,
  pending_confirmation: dict | None,
  card: dict | None,
  internal_note: str | None = None,
) -> None:
  """把执行计划/待确认动作/业务卡片落到消息上，刷新或轮询后不会丢失。

  meta 里的 plan_steps / intent_label / internal_note 属于「坐席可见」内容，
  买家端接口会做白名单过滤，绝不下发。
  """
  if ai_msg is None:
    return
  meta = parse_meta_safe(getattr(ai_msg, "meta", None))
  meta.update({
    "intent_label": intent_label,
    "plan_steps": plan_steps or [],
    "pending_confirmation": pending_confirmation,
    "card": card,
  })
  if internal_note:
    meta["internal_note"] = internal_note
  ai_msg.meta = json.dumps(meta, ensure_ascii=False)
  db.commit()


def _parse_tool_args(raw: str | dict | None) -> dict:
  if raw is None or raw == "":
    return {}
  if isinstance(raw, dict):
    return raw
  try:
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}
  except (json.JSONDecodeError, TypeError):
    return {}


def _tool_call_name(tc: dict) -> str:
  fn = tc.get("function") or {}
  return str(fn.get("name") or tc.get("name") or "").strip()


def _tool_call_id(tc: dict) -> str:
  return str(tc.get("id") or "")


def _tool_call_args(tc: dict) -> dict:
  fn = tc.get("function") or {}
  return _parse_tool_args(fn.get("arguments") if fn else tc.get("arguments"))


def _intent_from_tools(tools_called: list[str], *, high_risk: bool = False, grounded: bool = False) -> dict:
  if high_risk:
    return {
      "intent": "transfer",
      "label": INTENT_LABELS["transfer"],
      "confidence": 1.0,
      "source": "high_risk_regex",
    }
  if not tools_called:
    return {
      "intent": "direct_answer",
      "label": INTENT_LABELS.get("direct_answer", "直接回答"),
      "confidence": 0.7,
      "source": "llm_fc",
      "grounded": grounded,
    }
  key = "+".join(tools_called)
  if "transfer_to_human" in tools_called:
    label = INTENT_LABELS["transfer"]
  elif "calc_refund" in tools_called:
    label = INTENT_LABELS["action"]
  elif "query_order" in tools_called and "search_policy" not in tools_called:
    label = INTENT_LABELS["query"]
  elif "search_policy" in tools_called:
    label = INTENT_LABELS["consult"]
  else:
    label = key
  return {
    "intent": key,
    "label": label,
    "confidence": 0.85,
    "source": "llm_fc",
    "grounded": grounded,
  }


def _do_transfer(
  db: Session,
  conv: Conversation,
  company_settings,
  *,
  confidence: float = 0.35,
  sources_data: list | None = None,
  plan_steps: list | None = None,
  detail: str = "已进入待人工队列",
) -> tuple[Message, str, float, bool, list, list]:
  answer = company_settings.reject_message or TRANSFER_NOTE
  conv.status = "waiting_human"
  need_human = True
  sources_data = sources_data or []
  ai_msg = _save_ai_message(
    db, conv, answer, confidence, sources_data,
    meta={"internal_note": detail},
  )
  steps = list(plan_steps or [])
  steps.append({
    "id": "transfer",
    "title": "转人工",
    "status": "needs_confirm",
    "detail": detail,
    "demo": False,
  })
  return ai_msg, answer, confidence, need_human, sources_data, steps


def _build_refund_pending(
  db: Session,
  company_id: int,
  conv: Conversation,
  customer_name: str,
  refund_out: dict,
) -> tuple[dict, str, str]:
  """生成 HITL 待确认动作。

  返回 (pending, buyer_answer, internal_note)：
  - buyer_answer 是买家看到的客服话术（不含规则/试算/演示等内部措辞）
  - internal_note 只给坐席看（试算明细 + 风险说明）
  """
  result = refund_out.get("result") or {}
  # 幂等：同一会话已有一笔进行中的退货审核单时不再重复创建
  # （参照 Medusa：同一退货流程同时只允许一个活跃请求）
  existing_action = active_refund_action(
    db, company_id=company_id, conversation_id=conv.id,
  )
  if existing_action is not None:
    existing_payload = {}
    try:
      existing_payload = json.loads(existing_action.payload or "{}")
    except json.JSONDecodeError:
      existing_payload = {}
    pending = {
      "id": existing_action.id,
      "action": "refund_review",
      "title": "退款建议待审核",
      "detail": existing_action.detail,
      "payload": existing_payload,
      "demo": True,
    }
    answer = (
      f"您已有一笔退货申请在处理中（订单 {existing_payload.get('order_id', '')}），"
      "无需重复提交，售后客服会尽快为您跟进。"
    )
    return pending, answer, existing_action.detail or ""
  confirmation_id = str(uuid.uuid4())
  internal_note = refund_out.get("summary", "")
  pending = {
    "id": confirmation_id,
    "action": "refund_review",
    "title": "退款建议待审核",
    "detail": internal_note,
    "payload": result,
    "demo": True,
  }
  db.add(HumanReviewAction(
    id=confirmation_id,
    company_id=company_id,
    conversation_id=conv.id,
    customer_name=customer_name,
    action="refund_review",
    title="退款建议待审核",
    detail=internal_note,
    payload=json.dumps(result, ensure_ascii=False),
    status="pending_buyer",
    risk_reason="退款涉及资金动作，必须由坐席审核；系统仅提供试算。",
  ))
  db.commit()
  answer = refund_out.get("buyer_text") or (
    "已经帮您核对好了，需要我帮您提交退货申请吗？"
  )
  return pending, answer, internal_note


REPAIR_SYSTEM_PROMPT = """你是服饰电商售后客服。只能依据【政策资料】作答。
1. 数字、单位、尺码、时效、结论必须与资料原文一致，不得改写、不得推测、不得补充资料外的知识。
2. **必须用一句完整的话回答买家**，不要只丢符号或关键词（例如不要只回「L/M」）。
3. 资料里确实没有用户问的那一项时，回答：「这个问题需要人工确认一下，稍等为您转接。」
4. 如果买家的数值同时落在两个尺码的边界上，把两个都说出来，并说明是边界情况。"""

# 重答结果的长度下限。实测踩过：模型被"只许用原文"约束后，直接把回答压成了
# 「L/M」四个字符——数值校验能过，但这不是一条能发给买家的答复。
# 所以重答除了"对不对"，还要过一道"像不像话"。
MIN_REPAIR_CHARS = 10

# ---- 重答的时间预算（2026-11-03 修正）----
# 上一版写的是「已经超过 12 秒就不重答」。这个 12 是我拍的经验值，没有任何依据，
# 而且逻辑本身也不对：真正该守的是"这一条消息端到端别让买家等太久"，
# 不是"已经花了多少"。所以改成总预算制：
#   预算 = 单条回答端到端允许的最长等待（产品目标值）
#   重答要再花一次生成时间，预估按首次实测的 1.2 倍算
#   首次耗时 + 预估重答耗时 > 预算 → 不重答，直接转人工
# 这样阈值是自适应的：快的时候允许重答，慢的时候不硬撑。
#
# ⚠️ 15 秒同样是目标值，不是行业标准。它的依据只有两条：
#   ① 远小于平台考核的"3 分钟回复率"红线，不会因为重答拖垮考核；
#   ② 实测首次生成约 6 秒（免费档 GLM-4-Flash + embedding 串行），
#      重答一次约 12 秒，接近但不超过 15 秒。
# 只有 1 条实测样本，这个值必须校准——校准方法见
# docs/00_从这里开始…（用 50 条真实提问的 P50/P90 重定，不靠拍）。
FIRST_RESPONSE_BUDGET_MS = 15000
REPAIR_ESTIMATE_FACTOR = 1.2


def _can_afford_repair(elapsed_ms: int) -> bool:
  """首次耗时 + 预估重答耗时，还在总预算内才值得重答。"""
  return elapsed_ms + elapsed_ms * REPAIR_ESTIMATE_FACTOR <= FIRST_RESPONSE_BUDGET_MS


def _apply_anchor_guard(
  db: Session,
  company_id: int,
  conv: Conversation,
  company_settings,
  message: str,
  answer: str,
  sources_data: list,
  tools_called: list[str],
  elapsed_ms: int,
) -> tuple[str, list, bool, dict]:
  """生成之后把答案里的数值/结论拿回原文对账（2026-11-02 接入）。

  为什么必须放在这条路径上：买家端实际走的是 agent_loop（routers/public_chat.py
  直接调 run_agent_turn），不是 chat_for_buyer 那条旧 RAG 分支。第一版守卫接到了旧分支，
  线上实测完全没生效 —— 这是个真实踩过的坑，写在这里防复发。

  三档处理见 return 的 downgraded 标志：
    - 通过 → 保持原答案
    - 不过 → 用资料重答一次，仍不过 → 降级「人工确认」+ 转人工
  返回 (answer, sources_data, downgraded, guard_meta)
  """
  full_evidence = "\n".join(
    (s or {}).get("text", "") for s in (sources_data or []) if isinstance(s, dict)
  )
  evidence = full_evidence

  # 寒暄/要订单号/转人工话术不校验，否则会把正常流程也拦下来
  if not numeric_guard.looks_factual(answer):
    return answer, sources_data, False, {"anchor_guard": "skipped_non_factual"}

  # ---- 未检索就答：幻觉更常见的形态不是"检索到没用"，而是"压根没查" ----
  forced = False
  if not full_evidence:
    try:
      out = run_tool("search_policy", message, company_id=company_id,
                     fallback_to_first=False, query=message)
    except Exception:  # noqa: BLE001
      out = {}
    srcs = ((out or {}).get("result") or {}).get("sources") or []
    if srcs:
      forced = True
      # 保留原始字段（retrieval / keyword_hit_rate），否则事后无法判断
      # 这一条到底是向量检索来的还是词面兜底来的——排查时会瞎。
      sources_data = [
        {"doc_id": s.get("doc_id"), "title": s.get("title"),
         "category": s.get("category"), "text": s.get("text"), "score": s.get("score"),
         "retrieval": s.get("retrieval"), "keyword_hit_rate": s.get("keyword_hit_rate")}
        for s in srcs
      ]
      full_evidence = "\n".join((s.get("text") or "") for s in srcs)
      evidence = full_evidence

  # ---- 无证据作答：检索失败时最容易出的错（2026-11-03 新增）----
  # 实测发现：embedding 接口 429 时，search_policy 返回空 sources，
  # 模型于是"凭常识"把尺码答成了 S，而守卫拿到空证据等于空跑（meta 里 checked=0）。
  # 这不是"模型编造"，是系统在检索失败时**静默降级成自由发挥**——比编造更隐蔽，
  # 因为日志里看起来一切正常。
  # 产品规则：只要回答在陈述政策事实，就必须至少有一条证据撑着；没有就不许自动发送。
  # 宁可这一条转人工，也不能让一个没有出处的答案带着"自动回复"的标签发给买家。
  if not full_evidence:
    return numeric_guard.ANCHOR_DOWNGRADE_NOTE, sources_data, True, {
      "anchor_guard": "downgraded_no_evidence",
      "forced_retrieval": forced,
      "elapsed_ms": elapsed_ms,
    }

  # ---- 同主题圈定：避免"同单位跨主题串台"（问运费险，却被退款时效的 1-3 工作日放行）----
  scoped, scoped_term = numeric_guard.scope_evidence(message, sources_data or [])
  scoped_evidence = "\n".join((s.get("text") or "") for s in scoped) if scoped_term else ""

  # 圈定只能加严、不能放宽：两套证据都校验，任一不过就算不过
  results = []
  if full_evidence:
    results.append(numeric_guard.check(answer, full_evidence, message))
  if scoped_evidence and scoped_evidence != full_evidence:
    results.append(numeric_guard.check(answer, scoped_evidence, message))

  violations: list = []
  seen: set[str] = set()
  for r in results:
    for v in r.violations:
      if v.detail not in seen:
        seen.add(v.detail)
        violations.append(v)
  checked = max((r.checked for r in results), default=0)
  first = numeric_guard.GuardResult(not violations, violations, checked)

  if first.passed:
    return answer, sources_data, False, {
      "anchor_guard": "passed_after_forced_retrieval" if forced else "passed",
      "checked": first.checked,
      "scoped_by": scoped_term or None,
      "elapsed_ms": elapsed_ms,
    }

  # ---- 重答一次（只在有资料时值得重答；没资料重答也是编）----
  # 重答用全文证据：让模型自己去全文里找对的那一条，别被我圈定过的子集框住
  detail = "；".join(v.detail for v in first.violations[:2])
  repair = ""
  if full_evidence and _can_afford_repair(elapsed_ms):
    try:
      res = llm_service.complete(
        [
          {"role": "system", "content": REPAIR_SYSTEM_PROMPT},
          {"role": "user", "content": (
            f"## 政策资料\n{full_evidence}\n\n## 客户问题\n{message}\n\n"
            f"【必须修正】上一版回答出现了资料中没有的内容：{detail}。"
            "请只依据资料原文重答，不得出现资料里没有的数字、单位或结论。"
          )},
        ],
        temperature=0,
      )
      repair = (res.content or "").strip()
    except (ValueError, ExternalServiceError):
      repair = ""

  if repair and len(repair) >= MIN_REPAIR_CHARS:
    checks = [numeric_guard.check(repair, full_evidence, message)]
    if scoped_evidence and scoped_evidence != full_evidence:
      checks.append(numeric_guard.check(repair, scoped_evidence, message))
    if all(c.passed for c in checks):
      return repair, sources_data, False, {
        "anchor_guard": "retry_passed",
        "first": first.as_dict(),
        "scoped_by": scoped_term or None,
        "elapsed_ms": elapsed_ms,
      }

  # ---- 两次都不过：不给数字，交给人。误伤代价只是多转一次人工 ----
  return numeric_guard.ANCHOR_DOWNGRADE_NOTE, sources_data, True, {
    "anchor_guard": "downgraded",
    "first": first.as_dict(),
    "forced_retrieval": forced,
    "scoped_by": scoped_term or None,
    "repair_skipped_for_latency": bool(full_evidence and not _can_afford_repair(elapsed_ms)),
    "elapsed_ms": elapsed_ms,
  }


def run_agent_turn(
  db: Session,
  company_id: int,
  message: str,
  conversation_id: int | None = None,
  customer_name: str = "访客",
  on_delta=None,
) -> dict:
  """跑一轮对话。

  on_delta: 可选回调，收到模型增量文本时立即调用（流式输出用）。
            为 None 时行为与旧版完全一致（消息照样落库，只是不外发增量）。
            评测走的就是 on_delta=None 的同一条路径，所以指标口径不变。

  流式与安全校验的冲突（面试会被问，这里写清）：
  锚点守卫是「生成之后」才校验的，而流式是「生成之中」就发出去了。
  本项目的处理是：先流式发，若守卫判不过，再由上层（SSE 端点）发一条
  replace 事件把已显示内容整段替换为降级话术。理由——宁可让买家先看到
  2 秒可能被撤回的内容，也不要让他干等 7 秒；同时「最终呈现」仍然 100% 过校验。
  """
  company_settings = get_or_create_settings(db, company_id)
  threshold = company_settings.confidence_threshold
  conv = get_or_create_conversation(db, company_id, conversation_id, customer_name)

  # 先取历史（不含本条），作为多轮上下文
  history = _load_history(db, conv.id)

  db.add(Message(conversation_id=conv.id, role="customer", content=message, is_sent=True))
  db.commit()

  # ① 已在人工队列：保持旧行为
  if conv.status == "waiting_human":
    try:
      generate_suggestion(db, conv, message)
    except Exception:
      pass
    intent = {
      "intent": "transfer",
      "label": INTENT_LABELS["transfer"],
      "confidence": 1.0,
      "source": "human_mode",
    }
    append_trace({
      "conversation_id": conv.id,
      "company_id": company_id,
      "input": message,
      "intent": intent,
      "tools": [],
      "output": "",
      "needs_human": True,
      "grounded": False,
    })
    return _base_result(
      conv, None,
      answer="",
      confidence=0.0,
      need_human=True,
      sources=[],
      intent=intent,
      plan_steps=[],
      pending_confirmation=None,
      human_mode=True,
    )

  # ② 高危正则前置拦截：0 次 LLM
  if detect_high_risk(message):
    plan_steps = [{
      "id": "high_risk",
      "title": "高危前置拦截",
      "status": "done",
      "detail": "正则命中投诉/法律/曝光类，未调用大模型",
      "demo": False,
    }]
    ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
      db, conv, company_settings,
      confidence=0.35,
      plan_steps=plan_steps,
      detail="高危关键词前置拦截，已进入待人工队列",
    )
    intent = _intent_from_tools([], high_risk=True)
    _attach_meta(
      db, ai_msg,
      intent_label=intent.get("label"),
      plan_steps=plan_steps,
      pending_confirmation=None,
      card=None,
    )
    db.commit()
    append_trace({
      "conversation_id": conv.id,
      "company_id": company_id,
      "input": message,
      "intent": intent,
      "tools": [],
      "output": answer,
      "needs_human": True,
      "grounded": False,
      "source": "high_risk_regex",
      "llm_calls": 0,
    })
    return _base_result(
      conv, ai_msg,
      answer=answer,
      confidence=confidence,
      need_human=need_human,
      sources=sources_data,
      intent=intent,
      plan_steps=plan_steps,
      pending_confirmation=None,
      human_mode=_is_human_mode(db, conv),
    )

  # ③ 能力边界守卫：相似资料置信度再高，也不能猜实时库存、订单或缺失政策
  capability_reason = detect_unsupported_capability(message)
  if capability_reason:
    plan_steps = [{
      "id": "capability_guard",
      "title": "能力边界判断",
      "status": "done",
      "detail": capability_reason,
      "demo": False,
    }]
    ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
      db, conv, company_settings,
      confidence=0.35,
      plan_steps=plan_steps,
      detail="超出当前可核验的数据边界，已进入待人工队列",
    )
    intent = {
      "intent": "transfer",
      "label": INTENT_LABELS["transfer"],
      "confidence": 1.0,
      "source": "capability_guard",
    }
    _attach_meta(
      db, ai_msg,
      intent_label=intent.get("label"),
      plan_steps=plan_steps,
      pending_confirmation=None,
      card=None,
    )
    db.commit()
    append_trace({
      "conversation_id": conv.id,
      "company_id": company_id,
      "input": message,
      "intent": intent,
      "tools": [],
      "output": answer,
      "needs_human": True,
      "grounded": False,
      "source": "capability_guard",
      "llm_calls": 0,
    })
    return _base_result(
      conv, ai_msg,
      answer=answer,
      confidence=confidence,
      need_human=need_human,
      sources=sources_data,
      intent=intent,
      plan_steps=plan_steps,
      pending_confirmation=None,
      human_mode=_is_human_mode(db, conv),
    )

  # ④ function calling 主循环（带多轮上下文）
  tools_schema = list_tool_schemas()
  messages: list[dict] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
  messages.extend(_history_to_llm(history))
  messages.append({"role": "user", "content": message + _carry_over_hint(history, message)})
  tools_log: list[dict] = []
  tools_called: list[str] = []
  plan_steps: list[dict] = []
  sources_data: list = []
  pending = None
  grounded = False
  confidence = 0.7
  need_human = False
  answer = ""
  ai_msg = None
  llm_calls = 0
  t_start = time.monotonic()
  first_token_ms: float | None = None
  interrupted = False
  interrupt_reason = None
  start_round = 0

  # ③.4 身份/寒暄短路（2026-11-06 新增）
  #
  # 为什么必须有：问「你是谁」「你能干嘛」「你是机器人吗」时，这些句子在知识库里
  # 零命中 → 检索先行 → 置信度 0 → 直接转人工。实测线上表现是：
  #   买家：你是谁 → 客服：抱歉，这个问题我需要为您转接人工客服
  # 一个连自己是谁都答不出来的客服，用户不会信它能处理售后 —— 这就是"定位不清"的根因，
  # 不是 prompt 没写人设，而是**检索链路抢在了人设前面**。
  # 修法：身份/寒暄类问题在检索之前短路，用固定话术直答，0 次 LLM、0 次检索（≈5ms）。
  _meta_reply = detect_meta_question(message)
  if _meta_reply:
    answer = _meta_reply
    confidence = 0.9
    intent = {
      "intent": "direct_answer",
      "label": INTENT_LABELS.get("direct_answer", "直接回答"),
      "confidence": 0.9,
      "source": "meta_fastpath",
      "grounded": True,
    }
    plan_steps.append({
      "id": "meta_reply", "title": "身份/寒暄直答", "status": "done",
      "detail": "无需检索政策资料", "demo": False,
    })
    ai_msg = _save_ai_message(db, conv, answer, confidence, [])
    _attach_meta(db, ai_msg, intent_label=intent["label"], plan_steps=plan_steps,
                 pending_confirmation=None, card=None)
    db.commit()
    append_trace({
      "conversation_id": conv.id, "company_id": company_id, "input": message,
      "intent": intent, "tools": [], "output": answer,
      "needs_human": False, "grounded": True, "llm_calls": 0,
      "route": "meta_fastpath", "elapsed_ms": int((time.monotonic() - t_start) * 1000),
    })
    return _base_result(
      conv, ai_msg,
      answer=answer, confidence=confidence, need_human=False, sources=[],
      intent=intent, plan_steps=plan_steps, pending_confirmation=None,
      human_mode=_is_human_mode(db, conv),
    )

  # ③.5 检索先行：跳过「模型决定要不要查资料」那一轮（2026-11-06）
  #
  # 为什么可以跳：在非「查订单/办退款/查物流」的问题上，决策轮产出的工具
  # 100% 是 search_policy，这 2.3s 是纯开销。而实测 47 道政策题里模型有 23 道
  # 压根没查就答了——「让模型自觉查资料」本身就不如「先查了再说」可靠。
  #
  # 实现上没有另写一条链路：只是把「assistant 发起 search_policy → tool 返回结果」
  # 这两条消息预先塞进 messages，然后主循环从第 1 轮开始跑。
  # 这样低置信转人工、知识缺口回流、事实锚点守卫，全部复用原有代码，
  # 不存在「快路径一套逻辑、慢路径另一套逻辑」的分叉。
  if settings.FAST_POLICY_ROUTE and should_prefetch_policy(message):
    prefetch_out = run_tool(
      "search_policy", message, company_id=company_id,
      fallback_to_first=False, query=message,
    )
    p_res = prefetch_out.get("result") or {}
    p_srcs = p_res.get("sources") or []
    p_conf = float(p_res.get("confidence") or 0.0)
    confidence = p_conf
    grounded = True
    sources_data = [
      {
        "doc_id": s.get("doc_id", 0),
        "title": s.get("title", ""),
        "category": s.get("category", ""),
        "text": s.get("text", ""),
        "score": s.get("score", 0.0),
      }
      for s in p_srcs
    ]
    tools_log.append({"name": "search_policy", "args": {"query": message}, "output": prefetch_out})
    tools_called.append("search_policy")
    plan_steps.append({
      "id": "search_policy",
      "title": "search_policy",
      "status": "done" if prefetch_out.get("ok") else "pending",
      "detail": prefetch_out.get("summary", ""),
      "demo": False,
    })
    record_knowledge_gap(db, company_id, message, p_conf, threshold)

    if p_conf < threshold or not p_srcs:
      # 与主循环里 search_policy 分支同一套判断：资料不够就交给人，不硬答
      ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
        db, conv, company_settings,
        confidence=p_conf if p_conf > 0 else 0.25,
        sources_data=sources_data,
        plan_steps=plan_steps,
        detail=f"检索置信度 {p_conf:.2f} < 阈值 {threshold}，已转人工",
      )
      intent = {
        "intent": "search_policy",
        "label": INTENT_LABELS.get("consult", "咨询类"),
        "confidence": p_conf,
        "source": "fast_policy_route",
        "grounded": True,
        "interrupt": "low_confidence_rag",
      }
      _attach_meta(
        db, ai_msg,
        intent_label=intent.get("label"),
        plan_steps=plan_steps,
        pending_confirmation=None,
        card=None,
      )
      db.commit()
      append_trace({
        "conversation_id": conv.id,
        "company_id": company_id,
        "input": message,
        "intent": intent,
        "tools": [{"name": "search_policy", "args": {"query": message},
                   "summary": prefetch_out.get("summary"),
                   "source": prefetch_out.get("source"),
                   "needs_human": prefetch_out.get("needs_human")}],
        "output": answer,
        "needs_human": True,
        "grounded": True,
        "llm_calls": 0,
        "interrupt_reason": "low_confidence_rag",
        "route": "fast_policy",
        "elapsed_ms": int((time.monotonic() - t_start) * 1000),
      })
      return _base_result(
        conv, ai_msg,
        answer=answer,
        confidence=confidence,
        need_human=need_human,
        sources=sources_data,
        intent=intent,
        plan_steps=plan_steps,
        pending_confirmation=None,
        human_mode=_is_human_mode(db, conv),
      )

    call_id = "prefetch_search_policy"
    messages.append({
      "role": "assistant",
      "content": None,
      "tool_calls": [{
        "id": call_id,
        "type": "function",
        "function": {"name": "search_policy",
                     "arguments": json.dumps({"query": message}, ensure_ascii=False)},
      }],
    })
    messages.append({
      "role": "tool",
      "tool_call_id": call_id,
      "content": json.dumps(prefetch_out, ensure_ascii=False),
    })
    start_round = 1

  try:
    for _round in range(start_round, MAX_TOOL_ROUNDS):
      # 决策轮 vs 生成轮，分开对待（2026-11-06 实测结论）：
      #   带 tools 的「决策轮」不产出用户可见文本，流式对它零收益还慢 0.5~0.7s
      #   （实测：同一问句非流式 2.24s / 流式 3.19s，因为流式要等 tool_calls 分片收全）；
      #   而「生成轮」流式能把首字从 ~3s 压到 ~0.5s。
      # 所以：决策轮（只有 start_round==0 那轮才叫决策轮）走非流式，其余走流式。
      # 走检索先行时 start_round=1，第一轮就已经是终答轮，直接流式。
      #
      # 预取路径下这一轮**不传 tools**：资料已经查完了，这一轮的任务只是「照着资料说」，
      # 把 4 个工具的 schema 再塞进去纯属负担——实测首 token 从 1.65s 涨到 2.4~3.7s。
      round_tools = None if start_round else tools_schema
      if _round == 0 and start_round == 0:
        result = llm_service.complete(messages, temperature=0, tools=round_tools)
      else:
        result = llm_service.stream_complete(
          messages,
          temperature=0,
          tools=round_tools,
          on_delta=on_delta,
        )
      llm_calls += 1
      if result.first_token_ms and first_token_ms is None:
        first_token_ms = result.first_token_ms
      tool_calls = result.tool_calls or []

      if not tool_calls:
        answer = (result.content or "").strip()
        # 仅当整轮从未调过任何工具时标注「未检索」；有工具后再生成终答不算 direct
        if not tools_called and not grounded:
          plan_steps.append({
            "id": "direct",
            "title": "直接回答",
            "status": "done",
            "detail": "未检索知识库（模型未调用 search_policy）",
            "demo": False,
          })
        break

      # 把 assistant 的 tool_calls 回灌进 messages（GLM OpenAI 兼容）
      assistant_msg: dict = {
        "role": "assistant",
        "content": result.content or None,
        "tool_calls": tool_calls,
      }
      messages.append(assistant_msg)

      for tc in tool_calls:
        name = _tool_call_name(tc)
        args = _tool_call_args(tc)
        call_id = _tool_call_id(tc)

        # 原始用户 message 与模型参数分开传；calc_refund 穿着检测必须跑在用户原话上
        out = run_tool(
          name,
          message,
          company_id=company_id,
          customer_name=conv.customer_name,  # 订单归属校验用，不进 schema
          fallback_to_first=False,
          **args,
        )
        tools_log.append({"name": name, "args": args, "output": out})
        tools_called.append(name)

        # 参数补全重试：模型没把单号传给试算时，用本轮查到的订单号补齐再算一次
        # 归属校验失败不重试 —— 重试也还是同一个结果，白烧一次工具调用
        if (name == "calc_refund" and out.get("needs_clarification")
            and out.get("error_code") != "owner_mismatch"):
          oid = str(args.get("order_id") or "").strip() or extract_order_id(message) or _last_order_id(tools_log)
          if oid:
            retry = run_tool(
              "calc_refund", message,
              company_id=company_id,
              customer_name=conv.customer_name,
              fallback_to_first=False,
              order_id=oid,
              amount=args.get("amount"),
              days_since_purchase=args.get("days_since_purchase"),
            )
            if retry.get("ok"):
              out = retry
              tools_log[-1]["output"] = retry

        demo = (out.get("source") or "").startswith("demo") or bool(
          (out.get("result") or {}).get("demo")
        )
        plan_steps.append({
          "id": name,
          "title": name,
          "status": "done" if out.get("ok") else "pending",
          "detail": out.get("summary", ""),
          "demo": demo,
        })

        # 缺少业务关键参数时直接追问，不允许工具自行补造演示参数。
        if out.get("needs_clarification"):
          answer = out.get("buyer_text") or out.get("summary") or "请补充必要信息后再试。"
          confidence = 1.0
          plan_steps[-1]["status"] = "needs_input"
          plan_steps[-1]["detail"] = out.get("summary") or answer
          interrupted = True
          interrupt_reason = "needs_clarification"
          break

        # 未知工具、参数校验失败或工具异常不能继续生成“已完成”。
        if not out.get("ok") and (out.get("source") == "system" or out.get("error_code")):
          ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
            db, conv, company_settings,
            confidence=0.2,
            sources_data=sources_data,
            plan_steps=plan_steps,
            detail=out.get("summary") or "工具调用失败，已转人工",
          )
          interrupted = True
          interrupt_reason = name or "tool_error"
          break

        # —— search_policy：知识缺口回流 + 低置信硬中断 ——
        if name == "search_policy":
          res = out.get("result") or {}
          srcs = res.get("sources") or []
          conf = float(res.get("confidence") or 0.0)
          confidence = conf
          grounded = True
          sources_data = [
            {
              "doc_id": s.get("doc_id", 0),
              "title": s.get("title", ""),
              "category": s.get("category", ""),
              "text": s.get("text", ""),
              "score": s.get("score", 0.0),
            }
            for s in srcs
          ]
          record_knowledge_gap(db, company_id, message, conf, threshold)

          if conf < threshold or not srcs:
            # 低置信/无资料：忽略模型后续意图，立即转人工，不再追加 LLM
            messages.append({
              "role": "tool",
              "tool_call_id": call_id,
              "content": json.dumps(out, ensure_ascii=False),
            })
            ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
              db, conv, company_settings,
              confidence=conf if conf > 0 else 0.25,
              sources_data=sources_data,
              plan_steps=plan_steps,
              detail=f"检索置信度 {conf:.2f} < 阈值 {threshold}，已转人工",
            )
            interrupted = True
            interrupt_reason = "low_confidence_rag"
            break

        # —— needs_human 一票否决（代码判定）——
        if out.get("needs_human"):
          messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(out, ensure_ascii=False),
          })
          eligible = bool((out.get("result") or {}).get("eligible"))
          if name == "calc_refund" and eligible:
            # HITL 确认卡：不立刻改 waiting_human
            pending, answer, internal_note = _build_refund_pending(
              db, company_id, conv, customer_name, out
            )
            confidence = 0.75
            need_human = True
            ai_msg = _save_ai_message(
              db, conv, answer, confidence, sources_data,
              meta={"internal_note": internal_note},
            )
            plan_steps.append({
              "id": "hitl",
              "title": "提交人工审核",
              "status": "needs_confirm",
              "detail": "高风险退款建议，需买家确认后提交坐席审核；系统不会自动退款",
              "demo": False,
            })
            interrupted = True
            interrupt_reason = "calc_refund_hitl"
          else:
            # transfer_to_human，或不符合自助退款条件（超期/已穿着）：直接转人工，
            # 不给买家「确认提交」按钮，避免让买家确认一个注定被拒的动作
            ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
              db, conv, company_settings,
              confidence=0.35,
              sources_data=sources_data,
              plan_steps=plan_steps,
              detail=(out.get("result") or {}).get("reason") or out.get("summary") or "已转人工",
            )
            if name == "calc_refund" and out.get("buyer_text"):
              ai_msg.content = out["buyer_text"].strip()
              answer = ai_msg.content
              db.commit()
            interrupted = True
            interrupt_reason = name or "needs_human"
          break

        messages.append({
          "role": "tool",
          "tool_call_id": call_id,
          "content": json.dumps(out, ensure_ascii=False),
        })

      if interrupted:
        break
    else:
      # for-else：正常跑完 MAX_TOOL_ROUNDS 仍未得到最终回答
      if not answer and not interrupted:
        ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
          db, conv, company_settings,
          confidence=0.3,
          sources_data=sources_data,
          plan_steps=plan_steps,
          detail=f"超过最大工具轮数 {MAX_TOOL_ROUNDS}，兜底转人工",
        )
        interrupted = True
        interrupt_reason = "max_rounds"

  except (ValueError, ExternalServiceError) as e:
    logger.warning("agent FC loop failed: %s", e)
    ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
      db, conv, company_settings,
      confidence=0.2,
      sources_data=sources_data,
      plan_steps=plan_steps,
      detail=f"大模型调用失败，已转人工：{e}",
    )
    interrupt_reason = "llm_error"

  # 空转兜底：模型只回了「请稍等 / 我帮您查」却没真正调工具 —— 代码替它把事办完。
  # 这是「模型优先 + 代码兜底」的双保险：核心退款链路不允许因为模型偷懒而断在半路。
  if ai_msg is None and not interrupted and not tools_called and _looks_vacuous(answer):
    forced_oid = extract_order_id(message)
    if forced_oid:
      q_out = run_tool(
        "query_order", message, company_id=company_id,
        customer_name=conv.customer_name,
        fallback_to_first=False, order_id=forced_oid,
      )
      tools_log.append({"name": "query_order", "args": {"order_id": forced_oid}, "output": q_out})
      r_out = run_tool(
        "calc_refund", message, company_id=company_id,
        customer_name=conv.customer_name,
        fallback_to_first=False, order_id=forced_oid,
      )
      tools_log.append({"name": "calc_refund", "args": {"order_id": forced_oid}, "output": r_out})
      tools_called = ["query_order", "calc_refund"]
      grounded = True
      for t in tools_log:
        plan_steps.append({
          "id": t["name"],
          "title": t["name"],
          "status": "done" if (t["output"] or {}).get("ok") else "pending",
          "detail": (t["output"] or {}).get("summary", ""),
          "demo": True,
        })
      if (r_out.get("result") or {}).get("eligible"):
        pending, answer, internal_note = _build_refund_pending(
          db, company_id, conv, customer_name, r_out
        )
        confidence = 0.75
        need_human = True
        ai_msg = _save_ai_message(
          db, conv, answer, confidence, [],
          meta={"internal_note": internal_note},
        )
        plan_steps.append({
          "id": "hitl",
          "title": "提交人工审核",
          "status": "needs_confirm",
          "detail": "高风险退款建议，需买家确认后提交坐席审核；系统不会自动退款",
          "demo": False,
        })
      else:
        ai_msg, answer, confidence, need_human, sources_data, plan_steps = _do_transfer(
          db, conv, company_settings,
          confidence=0.35,
          sources_data=sources_data,
          plan_steps=plan_steps,
          detail=(r_out.get("result") or {}).get("reason") or "退款条件不满足，转人工",
        )
        if r_out.get("buyer_text"):
          ai_msg.content = r_out["buyer_text"].strip()
          answer = ai_msg.content
          db.commit()
      interrupt_reason = "vacuous_fallback"

  # 正常结束：模型给出最终文本（未走中断路径）
  if ai_msg is None:
    if not answer:
      answer = company_settings.reject_message or TRANSFER_NOTE
      need_human = True
      conv.status = "waiting_human"
      confidence = 0.3

    # ---- 事实锚点守卫（2026-11-02）----
    # 生成之后再把数值/结论拿回原文对账；对不上就重答一次，仍对不上就降级转人工。
    guard_meta: dict = {}
    if answer and not need_human:
      answer, sources_data, downgraded, guard_meta = _apply_anchor_guard(
        db, company_id, conv, company_settings, message,
        answer, sources_data, tools_called,
        elapsed_ms=int((time.monotonic() - t_start) * 1000),
      )
      if downgraded:
        need_human = True
        confidence = min(confidence, 0.3)
        conv.status = "waiting_human"
        plan_steps.append({
          "id": "anchor_guard",
          "title": "数值对账未通过，已转人工",
          "status": "done",
          "detail": "回答里的数字/结论与知识库原文对不上，已降级为人工确认，不向买家给出具体数值",
          "demo": False,
        })

    # ---- 预取路径的转人工兜底（2026-11-06）----
    # 走检索先行时这一轮没有 tools，模型没法调 transfer_to_human，
    # 只能「用嘴说」需不需要转。如果它说了「需要人工确认/转接」，就必须真的转，
    # 否则买家看到「我给您转人工」而系统状态还是 AI 已答，会话永远进不了人工队列。
    if start_round and not need_human and answer and _looks_like_transfer_talk(answer):
      need_human = True
      confidence = min(confidence, 0.35)
      conv.status = "waiting_human"
      plan_steps.append({
        "id": "transfer",
        "title": "转人工",
        "status": "needs_confirm",
        "detail": "模型判断资料不足，已进入待人工队列",
        "demo": False,
      })

    ai_msg = _save_ai_message(db, conv, answer, confidence, sources_data, meta=guard_meta or None)

  intent = _intent_from_tools(tools_called, grounded=grounded)
  if interrupt_reason:
    intent["interrupt"] = interrupt_reason

  card = _order_card(tools_log)
  _attach_meta(
    db, ai_msg,
    intent_label=intent.get("label"),
    plan_steps=plan_steps,
    pending_confirmation=pending,
    card=card,
  )

  db.commit()
  append_trace({
    "conversation_id": conv.id,
    "company_id": company_id,
    "input": message,
    "intent": intent,
    "tools": [
      {
        "name": t["name"],
        "args": t.get("args"),
        "summary": (t.get("output") or {}).get("summary"),
        "source": (t.get("output") or {}).get("source"),
        "needs_human": (t.get("output") or {}).get("needs_human"),
      }
      for t in tools_log
    ],
    "output": answer,
    "needs_human": need_human,
    "pending_confirmation_id": pending["id"] if pending else None,
    "grounded": grounded,
    "llm_calls": llm_calls,
    "interrupt_reason": interrupt_reason,
    # 延迟埋点（2026-11-06）：没有埋点就只能靠"感觉 6.9 秒"，无法归因、无法证伪改造效果
    "elapsed_ms": int((time.monotonic() - t_start) * 1000),
    "first_token_ms": first_token_ms,
  })

  return _base_result(
    conv,
    ai_msg,
    answer=answer,
    confidence=confidence,
    need_human=need_human,
    sources=sources_data,
    intent=intent,
    plan_steps=plan_steps,
    pending_confirmation=pending,
    human_mode=_is_human_mode(db, conv),
    card=card,
  )


def confirm_pending_action(
  db: Session,
  company_id: int,
  confirmation_id: str,
  conversation_id: int | None = None,
  customer_name: str = "访客",
) -> dict:
  item = db.query(HumanReviewAction).filter(
    HumanReviewAction.id == confirmation_id,
    HumanReviewAction.company_id == company_id,
  ).first()
  if not item:
    raise ValueError("确认单不存在或已失效")
  if item.status not in {"pending", "pending_buyer"}:
    raise ValueError("该确认单已处理")

  if conversation_id is not None and conversation_id != item.conversation_id:
    raise ValueError("确认单与会话不匹配")

  conv = get_or_create_conversation(
    db, company_id, item.conversation_id, customer_name
  )
  try:
    payload = json.loads(item.payload or "{}")
  except json.JSONDecodeError:
    payload = {}
  from_status = item.status
  item.status = "waiting_review"
  item.buyer_confirmed_at = datetime.utcnow()
  add_review_event(
    db,
    item,
    from_status=from_status,
    to_status="waiting_review",
    actor_type="buyer",
    note="买家确认提交人工审核",
  )
  db.commit()

  conv.status = "waiting_human"
  # 买家看到的是客服话术；金额/单号等内部明细只写 internal_note
  answer = (
    "好的，退货申请已经帮您提交了，售后客服会尽快为您办理，"
    "后续进度会在这里同步给您。"
  )
  ai_msg = _save_ai_message(db, conv, answer, 0.9, [])
  _attach_meta(
    db, ai_msg,
    intent_label="操作类",
    plan_steps=[
      {"id": "hitl", "title": "买家确认", "status": "done", "detail": "买家已确认，退款建议已提交坐席审核", "demo": True}
    ],
    pending_confirmation=None,
    card=None,
    internal_note=(
      f"买家已确认提交：建议退款 ¥{payload.get('refund_amount', 0)}"
      f"（订单 {payload.get('order_id', 'DEMO')}），状态 pending_buyer → waiting_review，未自动打款。"
    ),
  )
  _clear_pending_meta(db, conv.id, confirmation_id)
  append_trace({
    "conversation_id": conv.id,
    "company_id": company_id,
    "input": f"[confirm] {confirmation_id}",
    "intent": {"intent": "action", "label": "操作类", "source": "hitl_confirm"},
    "tools": [],
    "output": answer,
    "needs_human": True,
    "pending_confirmation_id": confirmation_id,
    "confirmed": True,
    "grounded": False,
  })
  return {
    "conversation_id": conv.id,
    "message_id": ai_msg.id,
    "answer": answer,
    "confidence": 0.9,
    "need_human": True,
    "human_mode": True,
    "sources": [],
    "intent": "action",
    "intent_label": "操作类",
    "plan_steps": [
      {"id": "hitl", "title": "买家确认", "status": "done", "detail": "买家已确认，退款建议已提交坐席审核", "demo": True}
    ],
    "pending_confirmation": None,
    "review_status": "waiting_review",
    "terminal_state": "waiting_review",
  }
