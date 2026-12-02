/**
 * SSE 流式客户端。
 *
 * 为什么不用原生 EventSource：原生 EventSource 只支持 GET 且无法携带
 * Authorization 请求头。问答接口需要 POST（问题体较长）并携带 JWT，
 * 因此这里用 fetch + ReadableStream 手工解析 text/event-stream。
 *
 * 用法：
 *   const stream = await openSseStream({ url, body, onEvent })
 *   stream.abort()  // 用户取消
 */

import { ApiError } from '@/api/http'
import { BizCode } from '@/types/api'
import { getAccessToken } from '@/utils/token'

/** 后端推送的 SSE 事件类型（阶段 5/6 由后端定义具体字段） */
export interface SseEvent {
  /** 事件名：status / delta / citation / verify / done / error */
  event: string
  /** 事件负载（已 JSON 解析，解析失败时为原始字符串） */
  data: unknown
}

export interface SseOptions {
  url: string
  body?: unknown
  method?: 'POST' | 'GET'
  /** 收到一个事件时回调 */
  onEvent: (event: SseEvent) => void
  /** 流正常结束 */
  onDone?: () => void
  /** 出错时回调；abort 不触发 */
  onError?: (error: Error) => void
  /** 自定义请求头 */
  headers?: Record<string, string>
}

export interface SseHandle {
  abort: () => void
  done: Promise<void>
}

/**
 * 打开一条 SSE 流。返回句柄，可随时 abort。
 */
export function openSseStream(options: SseOptions): SseHandle {
  const controller = new AbortController()

  const done = (async () => {
    const token = getAccessToken()
    let response: Response
    try {
      response = await fetch(options.url, {
        method: options.method ?? 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          ...(options.headers ?? {}),
        },
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: controller.signal,
      })
    } catch (err) {
      if ((err as Error).name === 'AbortError') return
      const error = new ApiError('无法连接问答服务，请稍后重试', BizCode.DEPENDENCY_ERROR, 0)
      options.onError?.(error)
      return
    }

    if (!response.ok) {
      let message = `问答服务返回异常状态 ${response.status}`
      let code: number = BizCode.INTERNAL_ERROR
      try {
        const body = (await response.json()) as { message?: string; code?: number }
        if (body?.message) message = body.message
        if (typeof body?.code === 'number') code = body.code
      } catch {
        // 响应体不是 JSON，保留默认说明
      }
      options.onError?.(new ApiError(message, code, response.status))
      return
    }
    if (!response.body) {
      options.onError?.(new ApiError('浏览器不支持流式响应', BizCode.INTERNAL_ERROR, response.status))
      return
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    try {
      for (;;) {
        const { value, done: finished } = await reader.read()
        if (finished) break
        buffer += decoder.decode(value, { stream: true })

        // SSE 以空行分隔事件块
        let boundary = buffer.indexOf('\n\n')
        while (boundary !== -1) {
          const rawBlock = buffer.slice(0, boundary)
          buffer = buffer.slice(boundary + 2)
          const parsed = parseEventBlock(rawBlock)
          if (parsed) options.onEvent(parsed)
          boundary = buffer.indexOf('\n\n')
        }
      }
      // 处理最后可能残留的未闭合事件块
      const tail = parseEventBlock(buffer)
      if (tail) options.onEvent(tail)
      options.onDone?.()
    } catch (err) {
      if ((err as Error).name === 'AbortError') return
      options.onError?.(err as Error)
    } finally {
      reader.releaseLock()
    }
  })()

  return {
    abort: () => controller.abort(),
    done,
  }
}

/** 解析单个 SSE 事件块，返回 null 表示该块无有效数据（例如注释行） */
function parseEventBlock(block: string): SseEvent | null {
  const lines = block.split('\n')
  let event = 'message'
  const dataLines: string[] = []

  for (const line of lines) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('event:')) {
      event = line.slice(6).trim()
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''))
    }
  }

  if (dataLines.length === 0) return null
  const raw = dataLines.join('\n')
  if (raw === '[DONE]') return { event: 'done', data: null }

  try {
    return { event, data: JSON.parse(raw) }
  } catch {
    return { event, data: raw }
  }
}
