// 验证前端 SSE 解析逻辑（与 frontend/src/api/public.js 的 streamPublicChat 同构）
// 目的：不装浏览器也能确认「帧切分 / 事件分发 / 增量拼接 / done 权威文本」都对
const BASE = 'http://127.0.0.1:8000'

async function streamPublicChat({ message, customerName, onDelta, onEvent }) {
  const resp = await fetch(`${BASE}/api/public/chat/stream?company_id=1`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message, customer_name: customerName }),
  })
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
  if (!resp.body) throw new Error('no body')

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
    try { payload = JSON.parse(dataLines.join('\n')) } catch { return }
    onEvent?.(event, payload)
    if (event === 'delta') { if (payload.text) onDelta?.(payload.text) }
    else if (event === 'done') donePayload = payload
    else if (event === 'error') throw new Error(payload.message)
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
  if (buffer.trim()) handleFrame(buffer)
  if (!donePayload) throw new Error('流式响应意外中断')
  return donePayload
}

const CASES = ['退货需要自己付运费吗', '165cm 55kg 穿什么码', '你好', '我要退货']

for (const q of CASES) {
  const t0 = Date.now()
  let first = null
  let acc = ''
  let deltas = 0
  let done = null
  try {
    done = await streamPublicChat({
      message: q,
      customerName: 'node验证',
      onDelta: (t) => { if (first === null) first = Date.now() - t0; acc += t; deltas += 1 },
    })
  } catch (e) {
    console.log(`【${q}】失败：${e.message}`)
    continue
  }
  const total = Date.now() - t0
  const finalAns = (done.answer || '').trim()
  const consistent = acc.trim() === finalAns
  console.log(`【${q}】`)
  console.log(`  首字 ${first === null ? '无' : first + 'ms'} | 总 ${total}ms | 增量包 ${deltas} 个`)
  console.log(`  done.answer 长度 ${finalAns.length} | 流式拼接与最终${consistent ? '一致 ✓' : '不一致（触发撤回，前端会用 done.answer 整段替换）'}`)
  console.log(`  need_human=${done.need_human} card=${done.card ? done.card.order_id : '无'} action=${done.action ? done.action.label : '无'}`)
  console.log(`  答案：${finalAns.slice(0, 60)}`)
  console.log()
}
