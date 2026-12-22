import { getStoredToken, handleUnauthorized } from './client'

export type SSEEventName =
  | 'stage'
  | 'clarify'
  | 'role_clarification'
  | 'disambiguate'
  | 'maintenance_degraded'
  | 'result'
  | 'summary_start'
  | 'summary_chunk'
  | 'summary_done'
  | 'summary_delta'
  | 'done'
  | 'error'

export type SSEHandlers = Partial<Record<SSEEventName, (data: unknown) => void>>

export interface SSEStreamOptions {
  url: string
  payload?: unknown
  signal?: AbortSignal
  headers?: Record<string, string>
  handlers?: SSEHandlers
  onEvent?: (event: string, data: unknown) => void
}

function dispatchBlock(block: string, options: SSEStreamOptions): void {
  let eventName = 'message'
  const dataLines: string[] = []
  for (const rawLine of block.split(/\r?\n/)) {
    if (!rawLine || rawLine.startsWith(':')) continue
    if (rawLine.startsWith('event:')) {
      eventName = rawLine.slice('event:'.length).trim()
    } else if (rawLine.startsWith('data:')) {
      dataLines.push(rawLine.slice('data:'.length).replace(/^ /, ''))
    }
  }
  const rawData = dataLines.join('\n').trim()
  if (!rawData) return
  let parsed: unknown = rawData
  if (rawData !== '[DONE]') {
    try {
      parsed = JSON.parse(rawData)
    } catch {
      parsed = rawData
    }
  }
  const handler = options.handlers?.[eventName as SSEEventName]
  handler?.(parsed)
  options.onEvent?.(eventName, parsed)
}

/**
 * 基于原生 fetch + response.body.getReader() 的 POST SSE 逐行解析器。
 * 自动携带 Authorization Bearer JWT，遇 401 清理登录态并通知跳转登录页。
 */
export async function streamSSE(options: SSEStreamOptions): Promise<void> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
    ...(options.headers ?? {}),
  }
  const token = getStoredToken()
  if (token) {
    headers.Authorization = `Bearer ${token}`
  }

  const response = await fetch(options.url, {
    method: 'POST',
    headers,
    body: options.payload === undefined ? undefined : JSON.stringify(options.payload),
    signal: options.signal,
  })

  if (!response.ok) {
    const text = await response.text()
    let detail = `HTTP ${response.status}`
    try {
      const parsed = text ? JSON.parse(text) : null
      if (parsed && typeof parsed === 'object' && 'detail' in parsed) {
        const rawDetail = (parsed as { detail: unknown }).detail
        detail = typeof rawDetail === 'string' ? rawDetail : JSON.stringify(rawDetail)
      } else if (text) {
        detail = text
      }
    } catch {
      if (text) detail = text
    }
    if (response.status === 401) {
      handleUnauthorized()
      throw new Error('登录已过期，请重新登录')
    }
    throw new Error(detail)
  }

  if (!response.body) {
    throw new Error('当前浏览器不支持流式响应（response.body 为空）')
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      while (true) {
        const match = buffer.match(/\r?\n\r?\n/)
        if (!match || match.index === undefined) break
        const block = buffer.slice(0, match.index)
        buffer = buffer.slice(match.index + match[0].length)
        if (block.trim()) dispatchBlock(block, options)
      }
    }
    buffer += decoder.decode()
    if (buffer.trim()) dispatchBlock(buffer, options)
  } finally {
    reader.releaseLock()
  }
}
