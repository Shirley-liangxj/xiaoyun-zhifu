"""智谱 GLM 大模型服务 - 文本生成 + function calling + 流式"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

import httpx

from app.core.config import settings
from app.services.errors import ExternalServiceError


@dataclass
class LLMResult:
  """complete() 的完整返回：内容 + 工具调用 + token用量 + 耗时"""
  content: str
  tool_calls: list[dict] = field(default_factory=list)
  usage: dict = field(default_factory=dict)  # {"prompt_tokens","completion_tokens","total_tokens"}
  latency_ms: float = 0.0
  finish_reason: str | None = None
  raw: dict | None = None
  # 流式首 token 耗时（毫秒）；非流式调用时为 None
  first_token_ms: float | None = None


class LLMService:
  """对话模型服务。默认智谱 GLM，2026-11-06 起支持切火山方舟（豆包）。"""

  def __init__(self):
    self.api_key = settings.LLM_API_KEY
    self.base_url = settings.LLM_BASE_URL
    self.model = settings.LLM_MODEL

  def _check_api_key(self):
    if not self.api_key or self.api_key == "your_zhipu_api_key_here":
      raise ValueError("未配置 LLM_API_KEY，请在 .env 中设置大模型 API 密钥")

  def _apply_provider_tweaks(self, payload: dict) -> None:
    """按服务商补必要参数（只加对方认的字段，不污染其他家的请求体）。

    目前只有一条：火山方舟的 seed 系列默认可能带「深度思考」，
    思考过程不产出可见文本，但首 token 会被拖到 3~6s。
    我们是售后客服问答，不需要推理链 —— 显式关掉，把首字压回 1s 级。
    实测对照见 docs 里 2026-11-06 的延迟拆解。
    """
    if "volces.com" in (self.base_url or ""):
      payload["thinking"] = {"type": "disabled"}

  def complete(
    self,
    messages: list[dict],
    temperature: float = 0.7,
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
  ) -> LLMResult:
    """
    调用对话补全 API，返回完整结果（含 tool_calls / usage / 耗时）。
    messages 格式: [{"role": "system"|"user"|"assistant"|"tool", "content": "...", ...}]
    tools 格式（可选）: [{"type":"function","function":{"name","description","parameters"}}]
    """
    self._check_api_key()
    payload = {
      "model": self.model,
      "messages": messages,
      "temperature": temperature,
    }
    self._apply_provider_tweaks(payload)
    if tools:
      payload["tools"] = tools
      if tool_choice is not None:
        payload["tool_choice"] = tool_choice

    start = time.perf_counter()
    try:
      with httpx.Client(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
        resp = client.post(
          f"{self.base_url}/chat/completions",
          headers={"Authorization": f"Bearer {self.api_key}"},
          json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        latency_ms = (time.perf_counter() - start) * 1000
        choice = data["choices"][0]
        msg = choice["message"]
        return LLMResult(
          content=msg.get("content") or "",
          tool_calls=msg.get("tool_calls") or [],
          usage=data.get("usage") or {},
          latency_ms=round(latency_ms, 1),
          finish_reason=choice.get("finish_reason"),
          raw=data,
        )
    except httpx.HTTPError as e:
      raise ExternalServiceError(f"大模型 API 请求失败: {e}") from e
    except (KeyError, IndexError, TypeError) as e:
      raise ExternalServiceError(f"大模型 API 响应格式异常: {e}") from e

  def chat(self, messages: list[dict], temperature: float = 0.7) -> str:
    """
    调用对话补全 API，只取文本内容（保持旧签名，兼容现有调用方）。
    messages 格式: [{"role": "system"|"user"|"assistant", "content": "..."}]
    """
    return self.complete(messages, temperature=temperature).content

  def stream_complete(
    self,
    messages: list[dict],
    temperature: float = 0.7,
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
    on_delta: Callable[[str], None] | None = None,
  ) -> LLMResult:
    """流式补全，但返回与非流式完全一样的 LLMResult。

    为什么返回值一致：评测和线上必须走同一条代码路径，否则题库指标就不能代表
    线上行为。区别只在于「要不要边生成边把增量吐给调用方」（on_delta）。

    关于 tool_calls 的流式处理（这是唯一容易踩坑的地方）：
    - 工具调用的 name / arguments 是**分片下发的**，必须按 index 累积，且
      arguments 是 JSON 字符串的碎片，中途截断解析必然失败。
    - 一旦本轮出现 tool_calls，就说明这一轮不会给用户输出文本，
      此时必须停止 on_delta —— 否则前端会先显示半截话，再跳成答案。
    """
    self._check_api_key()
    payload = {
      "model": self.model,
      "messages": messages,
      "temperature": temperature,
      "stream": True,
    }
    self._apply_provider_tweaks(payload)
    if tools:
      payload["tools"] = tools
      if tool_choice is not None:
        payload["tool_choice"] = tool_choice

    start = time.perf_counter()
    first_token_ms: float | None = None
    text_parts: list[str] = []
    slots: dict[int, dict] = {}
    usage: dict = {}
    finish_reason: str | None = None
    raw_last: dict | None = None

    try:
      # 读超时是「两个分片之间的最大间隔」，不是整条答复的总时长：
      # 只要模型还在吐字就不会触发，长答案照样能说完。
      # 但一旦卡住 20s，就必须立刻失败降级 —— 2026-11-06 实测出现过一次
      # 61.4s 的挂起（盲测 #14），用户端白等一分钟，比答不出来还糟。
      with httpx.Client(timeout=httpx.Timeout(connect=8.0, read=20.0, write=15.0, pool=10.0)) as client:
        with client.stream(
          "POST",
          f"{self.base_url}/chat/completions",
          headers={"Authorization": f"Bearer {self.api_key}"},
          json=payload,
        ) as resp:
          if resp.status_code != 200:
            body = resp.read().decode("utf-8", "ignore")[:300]
            raise ExternalServiceError(f"大模型流式请求失败: HTTP {resp.status_code} {body}")

          for line in resp.iter_lines():
            if not line:
              continue
            if not line.startswith("data:"):
              continue
            chunk_raw = line[5:].strip()
            if chunk_raw == "[DONE]":
              break
            try:
              chunk = json.loads(chunk_raw)
            except json.JSONDecodeError:
              continue
            raw_last = chunk
            if chunk.get("usage"):
              usage = chunk["usage"]

            choice = (chunk.get("choices") or [{}])[0]
            if choice.get("finish_reason"):
              finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}

            for tc in delta.get("tool_calls") or []:
              idx = int(tc.get("index", 0))
              slot = slots.setdefault(idx, {"id": "", "name": "", "arguments": ""})
              if tc.get("id"):
                slot["id"] += tc["id"]
              fn = tc.get("function") or {}
              if fn.get("name"):
                slot["name"] += fn["name"]
              if fn.get("arguments"):
                slot["arguments"] += fn["arguments"]

            piece = delta.get("content")
            if piece:
              if first_token_ms is None:
                first_token_ms = (time.perf_counter() - start) * 1000
              text_parts.append(piece)
              # 已经出现工具调用 → 这一轮的文本不是给用户的最终答复，不再外发
              if on_delta is not None and not slots:
                on_delta(piece)

    except httpx.HTTPError as e:
      raise ExternalServiceError(f"大模型 API 请求失败: {e}") from e
    except (KeyError, IndexError, TypeError) as e:
      raise ExternalServiceError(f"大模型 API 响应格式异常: {e}") from e

    tool_calls = [
      {
        "id": slot["id"] or f"call_{idx}",
        "type": "function",
        "function": {"name": slot["name"], "arguments": slot["arguments"]},
      }
      for idx, slot in sorted(slots.items())
      if slot["name"]
    ]

    return LLMResult(
      content="".join(text_parts),
      tool_calls=tool_calls,
      usage=usage,
      latency_ms=round((time.perf_counter() - start) * 1000, 1),
      finish_reason=finish_reason,
      raw=raw_last,
      first_token_ms=round(first_token_ms, 1) if first_token_ms is not None else None,
    )


# 单例
llm_service = LLMService()
