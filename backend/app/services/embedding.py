"""智谱 Embedding 服务 - 文本向量化

2026-11-06 重写重试与熔断策略，起因是实测数据：
  一次「退货需要自己付运费吗」端到端 9.06s，其中 6.53s 花在 embedding 上——
  额度已耗尽（1113 余额不足），但代码仍按「网络抖动」重试 3 次（等 1s + 2s），
  每次请求本身还要超时 0.3~0.5s，合计白等 6.5s 才降级到词面检索。

三条规则：
  1. 不可恢复错误（余额不足 / 鉴权失败 / 路径不存在）立即失败，一次都不重试。
     重试的前提是「等一下可能就好」，额度用完等一百年也不会好。
  2. 429 限流只重试 1 次（间隔 0.5s）。限流是「慢点就好了」，值一次。
  3. 熔断分两档：致命错误 10 分钟、网络类 60 秒。状态落盘，进程重启后仍然生效
     ——否则每次重启都要重新白等一轮，这在演示和评测里都会重复踩。

另外给查询向量加了一层进程内 LRU：演示/评测里同一批问题会被反复问，
命中即省一次外部调用（0.3~0.5s）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict

import httpx

from app.core.config import settings
from app.services.errors import ExternalServiceError

# 网络类错误：最多 2 次（首次 + 重试 1 次），间隔 1s
_NET_MAX_ATTEMPTS = 2
_NET_RETRY_WAIT = 1.0

# 限流：只加一次短重试
_RATE_RETRY_WAIT = 0.5

# 智谱 embedding 接口单次 input 上限 64 条（65 条即 400 Bad Request）。
# 取 32 留余量并降低限流风险；批间留 0.2s 间隔。
_EMBED_BATCH_LIMIT = 32
_EMBED_BATCH_INTERVAL = 0.2

# 熔断时长：致命错误（额度/鉴权）10 分钟，网络类 60 秒
COOLDOWN_FATAL_SEC = 600
COOLDOWN_NETWORK_SEC = 60

# 致命错误码：智谱返回 {"error":{"code":"1113","message":"余额不足或无可用资源包"}}
_FATAL_CODES = {"1113", "1000", "1001", "1002", "1003", "1004", "1211", "1261"}
_FATAL_STATUS = {400, 401, 403, 404}

# 查询向量缓存：key = sha1(model + 文本)，避免长文本占内存
_QUERY_CACHE_MAX = 512
_query_cache: "OrderedDict[str, list[float]]" = OrderedDict()

# 熔断状态落盘位置（backend/data/embed_state.json，与 traces.jsonl 同目录）
_STATE_PATH = os.path.join(
  os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
  "data", "embed_state.json",
)


class FatalEmbedError(ExternalServiceError):
  """不可恢复：重试没有意义，应立即降级并长时间熔断。"""


def _normalize_query(text: str) -> str:
  return " ".join((text or "").split())


def _cache_key(text: str) -> str:
  raw = f"{settings.EMBEDDING_MODEL}\x00{_normalize_query(text)}"
  return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> list[float] | None:
  vec = _query_cache.get(key)
  if vec is None:
    return None
  _query_cache.move_to_end(key)
  return vec


def _cache_put(key: str, vec: list[float]) -> None:
  _query_cache[key] = vec
  _query_cache.move_to_end(key)
  while len(_query_cache) > _QUERY_CACHE_MAX:
    _query_cache.popitem(last=False)


def _classify(resp: httpx.Response) -> str:
  """把失败响应分成 fatal / rate / transient 三类，决定要不要重试。"""
  code = ""
  try:
    body = resp.json()
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
      code = str(err.get("code") or "")
  except Exception:  # noqa: BLE001  响应不是 JSON，按状态码判断
    pass
  if code in _FATAL_CODES or resp.status_code in _FATAL_STATUS:
    return "fatal"
  if resp.status_code == 429:
    # 429 有两种：限流（可等）和额度耗尽（不可等）。带 1113 的一律按 fatal 处理。
    return "rate"
  if resp.status_code >= 500:
    return "transient"
  return "fatal"


class EmbeddingService:
  """调用智谱 embedding API 将文本转为向量"""

  def __init__(self):
    # 向量模型可独立配置（见 core/config.py 注释）；留空时自动回落对话模型的配置
    self.api_key = settings.embedding_api_key
    self.base_url = settings.embedding_base_url
    self.model = settings.EMBEDDING_MODEL
    self.style = (settings.EMBEDDING_API_STYLE or "openai").strip().lower()
    self._down_until = 0.0
    self._down_reason = ""
    self._load_state()

  # ---------- 熔断状态（落盘，跨进程有效） ----------
  def _load_state(self) -> None:
    try:
      with open(_STATE_PATH, "r", encoding="utf-8") as f:
        state = json.load(f)
      self._down_until = float(state.get("down_until") or 0)
      self._down_reason = str(state.get("reason") or "")
    except (OSError, ValueError):
      self._down_until = 0.0
      self._down_reason = ""

  def _save_state(self) -> None:
    try:
      os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
      with open(_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(
          {"down_until": self._down_until, "reason": self._down_reason},
          f, ensure_ascii=False,
        )
    except OSError:
      pass  # 状态盘写不进去不影响主流程，只是下次重启要多等一轮

  def is_available(self) -> bool:
    return time.time() >= self._down_until

  def down_reason(self) -> str:
    return self._down_reason if not self.is_available() else ""

  def remaining_cooldown(self) -> float:
    return max(0.0, self._down_until - time.time())

  def mark_down(self, reason: str, *, fatal: bool = False) -> None:
    cool = COOLDOWN_FATAL_SEC if fatal else COOLDOWN_NETWORK_SEC
    self._down_until = time.time() + cool
    self._down_reason = reason[:300]
    self._save_state()

  def mark_up(self) -> None:
    if self._down_until or self._down_reason:
      self._down_until = 0.0
      self._down_reason = ""
      self._save_state()

  def reset_for_test(self) -> None:
    self.mark_up()
    _query_cache.clear()

  # ---------- 对外接口 ----------
  def _check_api_key(self):
    if not self.api_key or self.api_key == "your_zhipu_api_key_here":
      raise ValueError("未配置 LLM_API_KEY，请在 .env 中设置智谱 API 密钥")

  def embed_text(self, text: str) -> list[float]:
    """单条文本向量化：先查进程内缓存，命中直接返回。"""
    key = _cache_key(text)
    hit = _cache_get(key)
    if hit is not None:
      return hit
    vec = self.embed_batch([text])[0]
    _cache_put(key, vec)
    return vec

  def embed_batch(self, texts: list[str]) -> list[list[float]]:
    """批量文本向量化。

    必须分批：智谱接口单次最多 64 条 input，超限直接 400。
    2026-11-04 修复——评测集从 40 题扩到 98 题后，一次性提交整批导致
    全批判失败、评测静默显示 0%（置信度回落到默认 0.25、全部判转人工）。
    """
    self._check_api_key()
    if not texts:
      return []

    vectors: list[list[float]] = []
    total = len(texts)
    for start in range(0, total, _EMBED_BATCH_LIMIT):
      chunk = texts[start : start + _EMBED_BATCH_LIMIT]
      try:
        vectors.extend(self._embed_chunk(chunk))
      except FatalEmbedError as e:
        raise ExternalServiceError(
          f"向量 API 不可用（第 {start + 1}-{start + len(chunk)} 条 / 共 {total} 条）: {e}"
        ) from e
      except ExternalServiceError as e:
        raise ExternalServiceError(
          f"向量 API 请求失败（第 {start + 1}-{start + len(chunk)} 条 / 共 {total} 条）: {e}"
        ) from e
      if start + _EMBED_BATCH_LIMIT < total:
        time.sleep(_EMBED_BATCH_INTERVAL)
    return vectors

  def _embed_chunk(self, texts: list[str]) -> list[list[float]]:
    """单批向量化。按 EMBEDDING_API_STYLE 分两种接口形态。

    重试策略（2026-11-06）：
      fatal      → 立刻 mark_down(10min) 并抛出，一次都不重试
      rate(429)  → 等 0.5s 重试 1 次，仍失败则 mark_down(60s)
      transient  → 等 1s 重试 1 次，仍失败则 mark_down(60s)

    multimodal 形态（火山方舟 doubao-embedding-vision）：
      接口只接受 /embeddings/multimodal，且**一次请求只返回一个向量**
      （多条 input 会被融合成一个），所以必须逐条调用。
      实测 40 块 ≈ 30s，只在重建索引时发生；线上每次只查 1 条，不影响延迟。
    """
    if self.style == "multimodal":
      return self._embed_multimodal(texts)

    if len(texts) > 64:
      raise ExternalServiceError(
        f"单批向量化请求超限：{len(texts)} 条，接口上限 64 条"
      )

    last_err: Exception | None = None
    attempt = 0
    while attempt < _NET_MAX_ATTEMPTS:
      attempt += 1
      try:
        with httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
          resp = client.post(
            f"{self.base_url}/embeddings",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": texts},
          )
        if resp.status_code == 200:
          data = resp.json()
          items = sorted(data["data"], key=lambda x: x["index"])
          self.mark_up()
          return [item["embedding"] for item in items]

        kind = _classify(resp)
        body = resp.text[:200]
        if kind == "fatal":
          self.mark_down(f"HTTP {resp.status_code} {body}", fatal=True)
          raise FatalEmbedError(f"HTTP {resp.status_code}（不可重试）: {body}")
        last_err = ExternalServiceError(f"HTTP {resp.status_code}: {body}")
        if kind == "rate" and attempt < _NET_MAX_ATTEMPTS:
          time.sleep(_RATE_RETRY_WAIT)
          continue
        if kind == "transient" and attempt < _NET_MAX_ATTEMPTS:
          time.sleep(_NET_RETRY_WAIT)
          continue
        self.mark_down(f"HTTP {resp.status_code} {body}", fatal=False)
        raise last_err
      except httpx.HTTPError as e:
        last_err = e
        if attempt < _NET_MAX_ATTEMPTS:
          time.sleep(_NET_RETRY_WAIT)
          continue
        self.mark_down(f"网络错误 {e}", fatal=False)
        raise ExternalServiceError(f"向量 API 请求失败: {e}") from e
      except (KeyError, IndexError, TypeError) as e:
        self.mark_down(f"响应格式异常 {e}", fatal=False)
        raise ExternalServiceError(f"向量 API 响应格式异常: {e}") from e

    raise ExternalServiceError(f"向量 API 请求失败: {last_err}") from last_err

  def _embed_multimodal(self, texts: list[str]) -> list[list[float]]:
    """逐条调用 /embeddings/multimodal（火山方舟多模态向量）。

    响应形态与标准 OpenAI 不同，必须逐条取：
      请求 {"model": M, "input": [{"type":"text","text":"..."}]}
      响应 {"data": {"embedding": [...]}}   ← data 是对象，不是数组
    一次传多条 input 会被融合成"一个"向量，所以这里必须一条一请求，
    绝不能像 openai 形态那样指望返回 len(texts) 个向量 —— 那会让 40 个块
    全被写成同一个向量，检索看起来正常但结果全是乱的。
    """
    out: list[list[float]] = []
    for i, t in enumerate(texts):
      last_err: Exception | None = None
      for attempt in range(1, _NET_MAX_ATTEMPTS + 1):
        try:
          with httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            resp = client.post(
              f"{self.base_url}/embeddings/multimodal",
              headers={"Authorization": f"Bearer {self.api_key}"},
              json={"model": self.model, "input": [{"type": "text", "text": t}]},
            )
          if resp.status_code == 200:
            body = resp.json()
            data = body.get("data")
            vec = data.get("embedding") if isinstance(data, dict) else None
            if not vec:
              raise ExternalServiceError(f"multimodal 响应无 embedding：{str(body)[:160]}")
            out.append(vec)
            self.mark_up()
            last_err = None
            break
          kind = _classify(resp)
          detail = resp.text[:200]
          if kind == "fatal":
            self.mark_down(f"HTTP {resp.status_code} {detail}", fatal=True)
            raise FatalEmbedError(f"HTTP {resp.status_code}（不可重试）: {detail}")
          last_err = ExternalServiceError(f"HTTP {resp.status_code}: {detail}")
          if attempt < _NET_MAX_ATTEMPTS:
            time.sleep(_RATE_RETRY_WAIT if kind == "rate" else _NET_RETRY_WAIT)
            continue
          self.mark_down(f"HTTP {resp.status_code} {detail}", fatal=False)
          raise last_err
        except FatalEmbedError:
          raise
        except ExternalServiceError as e:
          last_err = e
          if attempt >= _NET_MAX_ATTEMPTS:
            raise
        except httpx.HTTPError as e:
          last_err = e
          if attempt < _NET_MAX_ATTEMPTS:
            time.sleep(_NET_RETRY_WAIT)
            continue
          self.mark_down(f"网络错误 {e}", fatal=False)
          raise ExternalServiceError(f"向量 API 请求失败: {e}") from e
      if last_err is not None:
        raise ExternalServiceError(
          f"向量 API 请求失败（第 {i + 1} / {len(texts)} 条）: {last_err}"
        )
    return out

  def stats(self) -> dict:
    """给监控/诊断用：当前是否可用、还要熔断多久、缓存命中数。"""
    return {
      "available": self.is_available(),
      "down_reason": self.down_reason(),
      "cooldown_remaining_sec": round(self.remaining_cooldown(), 1),
      "query_cache_size": len(_query_cache),
    }


# 单例
embedding_service = EmbeddingService()
