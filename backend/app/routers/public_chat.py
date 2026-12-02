"""买家端公开对话路由 - 无需登录（带 IP 频控）"""
import asyncio
import json
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.agent import confirm_pending_action, run_agent_turn
from app.core.config import settings
from app.database import SessionLocal, get_db
from app.models import Company
from app.schemas.public import (
  PublicChatRequest,
  PublicChatResponse,
  PublicConfigOut,
  PublicConfirmRequest,
  PublicConversationOut,
  PublicOrderItemOut,
  PublicResolveRequest,
  PublicTransferRequest,
)
from app.services.errors import ExternalServiceError
from app.services.public_chat import (
  buyer_response,
  list_buyer_messages,
  list_buyer_orders,
  resolve_conversation,
  transfer_to_human,
)
from app.services.settings import get_or_create_settings

router = APIRouter(prefix="/api/public", tags=["买家端"])

# —— IP 频控：公开接口裸奔在公网上，没有这层任何人都能循环烧 LLM token ——
# 每 IP 每分钟最多 10 次会话类请求；窗口滚动清理，无需外部依赖（单进程演示规模够用）。
RATE_LIMIT = 10
RATE_WINDOW = 60
_rate_log: dict[str, deque] = defaultdict(deque)


def _client_ip(request: Request) -> str:
  # 优先取反代头；取不到就用直连地址
  fwd = request.headers.get("x-forwarded-for", "")
  return (fwd.split(",")[0].strip() if fwd else None) or (request.client.host if request.client else "unknown")


def rate_limit(request: Request) -> None:
  now = time.monotonic()
  q = _rate_log[_client_ip(request)]
  while q and now - q[0] > RATE_WINDOW:
    q.popleft()
  if len(q) >= RATE_LIMIT:
    raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="请求太频繁，请稍后再试")
  q.append(now)


def resolve_company_id(db: Session, company_id: int | None) -> int:
  """解析租户：显式 company_id 优先，否则回退默认公司。"""
  cid = company_id if company_id is not None else settings.DEFAULT_COMPANY_ID
  company = db.query(Company).filter(Company.id == cid).first()
  if not company:
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="企业不存在")
  return cid


@router.get("/config", response_model=PublicConfigOut, summary="买家端欢迎语")
def public_config(
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
):
  cid = resolve_company_id(db, company_id)
  company_settings = get_or_create_settings(db, cid)
  company = db.query(Company).filter(Company.id == cid).first()
  return PublicConfigOut(
    welcome_message=company_settings.welcome_message,
    company_name=company.name if company else "智能客服",
    company_id=cid,
    confidence_threshold=company_settings.confidence_threshold,
  )


@router.post("/chat", response_model=PublicChatResponse, summary="买家端 AI 对话（含意图控制层）")
def public_chat(
  body: PublicChatRequest,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
  _: None = Depends(rate_limit),
):
  cid = resolve_company_id(db, body.company_id if body.company_id is not None else company_id)
  try:
    result = run_agent_turn(
      db, cid, body.message, body.conversation_id, body.customer_name
    )
    return PublicChatResponse(**buyer_response(result))
  except ExternalServiceError as e:
    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))
  except Exception as e:
    raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"对话失败: {e}")


def _sse(event: str, data: dict) -> str:
  """SSE 帧。事件类型：
    meta  —— 会话 id（首个事件，前端据此记住 conversation_id）
    delta —— 增量文本
    done  —— 权威结果（answer 为最终文本；若与已流式渲染的不一致，前端整段替换）
    error —— 失败
  """
  return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat/stream", summary="买家端 AI 对话（SSE 流式，首字更快）")
async def public_chat_stream(
  body: PublicChatRequest,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
  _: None = Depends(rate_limit),
):
  """流式版买家对话。

  与非流式 /chat 跑的是**同一个** run_agent_turn，只是多传了一个 on_delta 回调，
  所以「答案内容、是否转人工、HITL 卡片」与非流式完全一致，不存在两套逻辑。

  为什么需要它：非流式要等模型把整段答案生成完才返回，实测端到端 7s 级；
  流式在首个 token（~1.5s）就能开始显示，用户感知等待时间大幅下降。

  anchor_guard 与流式的关系：守卫在生成后才校验，若判不过会把答案降级成
  「需人工核对」，此时 done.answer 与已流式的文本不同，前端按 done.answer 整段替换即可
  ——最终呈现给买家的内容仍然 100% 过了校验，只是显示过程中可能有一次「撤回重写」。
  """
  # 路由参数先落到普通变量：生成器在依赖清理之后才执行，不能再去碰 db / body
  cid = resolve_company_id(db, body.company_id if body.company_id is not None else company_id)
  message = body.message
  conversation_id = body.conversation_id
  customer_name = body.customer_name

  async def event_gen():
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    first_delta_at: dict[str, float] = {}

    def on_delta(piece: str) -> None:
      # run_agent_turn 跑在线程池里，不能直接 await，用 call_soon_threadsafe 回投
      if "t" not in first_delta_at:
        first_delta_at["t"] = time.perf_counter() - t_start
      loop.call_soon_threadsafe(queue.put_nowait, piece)

    def work() -> dict:
      # 线程内必须自己开 session：SQLAlchemy Session 不是线程安全的，
      # 直接复用请求级 session 会踩 check_same_thread 与事务交叉的坑。
      s = SessionLocal()
      try:
        return run_agent_turn(
          s, cid, message, conversation_id, customer_name, on_delta=on_delta
        )
      finally:
        s.close()

    t_start = time.perf_counter()
    fut = loop.run_in_executor(None, work)
    yield _sse("meta", {"conversation_id": conversation_id})

    sent: list[str] = []
    while True:
      if fut.done() and queue.empty():
        break
      try:
        piece = await asyncio.wait_for(queue.get(), timeout=0.05)
      except asyncio.TimeoutError:
        continue
      if isinstance(piece, str) and piece:
        sent.append(piece)
        yield _sse("delta", {"text": piece})

    try:
      result = fut.result()
    except Exception as e:  # noqa: BLE001  任何异常都要以事件形式告诉前端，不能静默断流
      yield _sse("error", {"message": f"对话失败: {e}"})
      return

    payload = buyer_response(result)
    streamed = "".join(sent)
    final = (payload.get("answer") or "").strip()
    # 只有「已经流式发过、但最终答案被守卫改掉」才算一次撤回
    payload["replaced"] = bool(streamed) and streamed.strip() != final
    payload["first_delta_ms"] = int(first_delta_at.get("t", 0) * 1000) or None
    yield _sse("done", payload)

  return StreamingResponse(
    event_gen(),
    media_type="text/event-stream",
    headers={
      "Cache-Control": "no-cache",
      "X-Accel-Buffering": "no",  # 关掉 nginx 缓冲，否则流式会被攒成一坨
      "Connection": "keep-alive",
    },
  )


@router.post("/confirm", response_model=PublicChatResponse, summary="确认高风险动作（HITL）")
def public_confirm(
  body: PublicConfirmRequest,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
  _: None = Depends(rate_limit),
):
  cid = resolve_company_id(db, body.company_id if body.company_id is not None else company_id)
  try:
    result = confirm_pending_action(
      db, cid, body.confirmation_id, body.conversation_id, body.customer_name
    )
    return PublicChatResponse(**buyer_response(result))
  except ValueError as e:
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/transfer", response_model=PublicChatResponse, summary="买家主动转人工")
def public_transfer(
  body: PublicTransferRequest,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
  _: None = Depends(rate_limit),
):
  cid = resolve_company_id(db, body.company_id if body.company_id is not None else company_id)
  result = transfer_to_human(db, cid, body.conversation_id, body.customer_name)
  return PublicChatResponse(**buyer_response(result))


@router.get("/conversations/{conversation_id}", response_model=PublicConversationOut, summary="买家拉取会话消息")
def public_messages(
  conversation_id: int,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
):
  cid = resolve_company_id(db, company_id)
  return PublicConversationOut(**list_buyer_messages(db, cid, conversation_id))


@router.get("/orders", response_model=list[PublicOrderItemOut], summary="买家端「我的订单」列表")
def public_orders(
  customer_name: str = Query(default="访客", max_length=50),
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
):
  """演示环境的订单列表：按昵称匹配演示订单，卡片点击代替手输单号。"""
  resolve_company_id(db, company_id)
  return list_buyer_orders(company_id or settings.DEFAULT_COMPANY_ID, customer_name, db=db)


@router.post("/resolve", response_model=PublicChatResponse, summary="买家确认问题已解决，结束咨询")
def public_resolve(
  body: PublicResolveRequest,
  company_id: int | None = Query(None, description="租户公司 ID"),
  db: Session = Depends(get_db),
  _: None = Depends(rate_limit),
):
  cid = resolve_company_id(db, body.company_id if body.company_id is not None else company_id)
  try:
    result = resolve_conversation(db, cid, body.conversation_id, body.customer_name)
  except ValueError as e:
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
  return PublicChatResponse(**buyer_response(result))
