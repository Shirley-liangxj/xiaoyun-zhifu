/**
 * 后端所有时间戳均以 UTC 存储（datetime.utcnow）且不带时区标记，
 * 直接 new Date(iso) 会被当成浏览器本地时间，导致显示早 8 小时。
 * 这里统一处理：无时区标记的字符串按 UTC 解析；已带 Z / ±hh:mm 的原样解析。
 */
export function parseServerTime(iso) {
  if (!iso) return null
  if (/[Zz]$|[+-]\d{2}:?\d{2}$/.test(iso)) return new Date(iso)
  const d = new Date(`${iso}Z`)
  return Number.isNaN(d.getTime()) ? new Date(iso) : d
}

export function fmtClock(iso) {
  const d = parseServerTime(iso)
  if (!d || Number.isNaN(d.getTime())) return ''
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
}

export function fmtDateTime(iso) {
  const d = parseServerTime(iso)
  if (!d || Number.isNaN(d.getTime())) return '—'
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}
