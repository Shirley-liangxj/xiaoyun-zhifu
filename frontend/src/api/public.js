import axios from 'axios'

const publicApi = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '',
  timeout: 30000,
})

function withCompany(companyId) {
  return companyId != null ? { company_id: companyId } : {}
}

export const getPublicConfig = (companyId) =>
  publicApi.get('/api/public/config', { params: withCompany(companyId) })

export const publicChat = (message, conversationId, customerName, companyId) =>
  publicApi.post('/api/public/chat', {
    message,
    conversation_id: conversationId || undefined,
    customer_name: customerName || '访客',
    company_id: companyId || undefined,
  }, { params: withCompany(companyId) })

/**
 * 流式对话（SSE）。
 *
 * 为什么不直接读 axios 的响应：浏览器里 axios 拿不到增量流，
 * 必须用 fetch + ReadableStream 自己解 SSE 帧。
 *
 * 事件协议（后端 app/routers/public_chat.py）：meta / delta / done / error。
 * done.answer 是权威文本——如果它和已经流式渲染出来的不一致，
 * 说明事实锚点守卫把答案降级了，前端要整段替换（见 done.replaced）。
 */
export async function streamPublicChat({
  message,
  conversationId,
  customerName,
  companyId,
  onDelta,
  signal,
}) {
  const base = import.meta.env.VITE_API_BASE_URL || ''
  const qs = companyId != null ? `?company_id=${encodeURIComponent(companyId)}` : ''
  const resp = await fetch(`${base}/api/public/chat/stream${qs}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message,
      conversation_id: conversationId || undefined,
      customer_name: customerName || '访客',
      company_id: companyId || undefined,
    }),
    signal,
  })
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`
    try {
      const body = await resp.json()
      if (body && body.detail) detail = body.detail
    } catch { /* 响应不是 JSON，就用状态码 */ }
    throw new Error(detail)
  }
  if (!resp.body) throw new Error('当前浏览器不支持流式响应')

  const reader = resp.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let donePayload = null

  const handleFrame = (frame) => {
    let event = 'message'
    const dataLines = []
    for (const line of frame.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim())
    }
    if (!dataLines.length) return
    let payload
    try {
      payload = JSON.parse(dataLines.join('\n'))
    } catch {
      return
    }
    if (event === 'delta') {
      if (payload.text) onDelta?.(payload.text)
    } else if (event === 'done') {
      donePayload = payload
    } else if (event === 'error') {
      throw new Error(payload.message || '对话失败')
    }
  }

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let idx
    while ((idx = buffer.indexOf('\n\n')) >= 0) {
      const frame = buffer.slice(0, idx)
      buffer = buffer.slice(idx + 2)
      handleFrame(frame)
    }
  }
  // 收尾：最后一个帧可能没有以空行结尾
  if (buffer.trim()) handleFrame(buffer)
  if (!donePayload) throw new Error('流式响应意外中断，请重试')
  return donePayload
}

export const transferToHuman = (conversationId, customerName, companyId) =>
  publicApi.post('/api/public/transfer', {
    conversation_id: conversationId || undefined,
    customer_name: customerName || '访客',
    company_id: companyId || undefined,
  }, { params: withCompany(companyId) })

export const confirmPublicAction = (confirmationId, conversationId, customerName, companyId) =>
  publicApi.post('/api/public/confirm', {
    confirmation_id: confirmationId,
    conversation_id: conversationId || undefined,
    customer_name: customerName || '访客',
    company_id: companyId || undefined,
  }, { params: withCompany(companyId) })

export const getPublicConversation = (conversationId, companyId) =>
  publicApi.get(`/api/public/conversations/${conversationId}`, {
    params: withCompany(companyId),
  })

export const getPublicOrders = (customerName, companyId) =>
  publicApi.get('/api/public/orders', {
    params: { customer_name: customerName || '访客', ...withCompany(companyId) },
  })

export const resolvePublicConversation = (conversationId, customerName, companyId) =>
  publicApi.post('/api/public/resolve', {
    conversation_id: conversationId,
    customer_name: customerName || '访客',
    company_id: companyId || undefined,
  }, { params: withCompany(companyId) })
