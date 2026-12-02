/** 校园问答接口：SSE 流式问答、历史会话与反馈。 */

import { request } from '@/api/http'
import { ApiError } from '@/api/http'
import type { PageData } from '@/types/api'
import { BizCode } from '@/types/api'
import { getAccessToken } from '@/utils/token'

/** 检索过滤条件 */
export interface QaFilters {
  categories?: string[]
  departments?: string[]
  effective_statuses?: string[]
  published_from?: string | null
  published_to?: string | null
  document_ids?: number[]
  include_inactive?: boolean
}

/** 提问请求 */
export interface AskPayload {
  question: string
  conversation_id?: number | null
  filters?: QaFilters | null
  top_k?: number | null
  use_llm_rewrite?: boolean
  /** 是否启用多智能体协同（默认开启）。关闭后按单一智能体快速路径处理。 */
  use_agents?: boolean
}

/** 结构化回答小节 */
export interface AnswerSections {
  conclusion: string
  conditions: string
  steps: string
  materials: string
  time_place: string
  risks: string
}

/** 引用来源 */
export interface Citation {
  index: number
  chunk_id: number
  document_id: number
  title: string
  department: string
  category: string
  page_number: number
  heading: string
  version: string
  source_url: string
  published_at: number
  published_text: string
  effective_status: string
  excerpt: string
  score: number
  dense_similarity: number | null
  cited: boolean
}

/** 服务端真实执行事件；序号在一次 run 内严格递增。 */
export interface TraceEvent {
  run_id: string
  sequence: number
  node_type: string
  status: 'started' | 'succeeded' | 'skipped' | 'failed' | 'degraded'
  timestamp: string
  elapsed_ms: number
  details: {
    agent?: string
    selected_agents?: string[]
    domains?: string[]
    source?: string
    fast_path?: boolean
    documents?: Array<{ chunk_id: number; title: string; excerpt: string; page_number: number; source_url?: string }>
    input_summary?: string
    output_summary?: string
    evidence_status?: string
    evidence_supported?: boolean | null
    reason?: string
    error?: string
    jev?: { status: string; elapsed_ms: number; error?: string }
    citations?: number[]
  }
}

/** 一个节点的执行记录（状态、耗时、命中文档、核验结论）。不含模型推理内容。 */
export interface AgentRun {
  node: string
  agent: string
  label: string
  status: 'succeeded' | 'degraded' | 'skipped' | 'failed'
  elapsed_ms: number
  document_count: number
  documents: Array<{
    chunk_id: number
    document_id: number
    title: string
    category: string
    department: string
    heading: string
    page_number: number
    published_at: number
    score: number
    excerpt: string
  }>
  detail: string
  llm_calls: number
  step: number
  started_offset_ms: number
}

/** 主控的结构化路由决策 */
export interface RouteDecision {
  domains: string[]
  primary_domain: string | null
  is_cross_domain: boolean
  complexity: 'simple' | 'complex'
  risk_level: 'low' | 'medium' | 'high'
  agents: string[]
  plans: Array<{ agent: string; sub_question: string; domains: string[] }>
  source: 'rule' | 'llm' | 'fallback'
  confidence: number
  reason: string
  fallback_used: boolean
  elapsed_ms: number
}

/** 一条核验发现 */
export interface VerificationIssue {
  check: 'evidence_coverage' | 'freshness' | 'condition_omission' | 'unsupported_claim'
  check_label: string
  severity: 'warning' | 'error'
  message: string
  evidence_indexes: number[]
}

/** 答案核验结论 */
export interface Verification {
  passed: boolean | null
  method: 'rule' | 'rule+llm' | 'skipped'
  issues: VerificationIssue[]
  issue_count: number
  cited_count: number
  citation_count: number
  newest_published_at: number
  elapsed_ms: number
  note: string
}

/** 问答结果 */
export interface AskResult {
  conversation_id: number
  qa_record_id: number
  run_id: string
  message_id: number | null
  question: string
  answer: string
  answer_status: 'answered' | 'refused' | 'failed'
  evidence_status: 'sufficient' | 'partial' | 'insufficient'
  evidence_note: string
  risk_level: 'low' | 'medium' | 'high'
  risk_notice: string
  sections: AnswerSections
  citations: Citation[]
  domains: string[]
  primary_domain: string | null
  is_multi_domain: boolean
  normalized_query: string
  rewrite_queries: string[]
  retrieval_ms: number
  generation_ms: number
  total_ms: number
  llm_calls: number
  prompt_tokens: number
  completion_tokens: number
  model_name: string
  degraded: boolean
  disclaimer: string
  // ---- 阶段 5：多智能体协同信息 ----
  route: RouteDecision
  verification: Verification
  agent_runs: AgentRun[]
  fast_path: boolean
  verify_ms: number
  step_count: number
  degraded_reasons: string[]
}

/** 会话列表项 */
export interface ConversationItem {
  id: number
  title: string
  category: string | null
  message_count: number
  last_message_at: string | null
  created_at: string
  updated_at: string
}

/** 会话消息 */
export interface ConversationMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  created_at: string | null
  structured_content: Record<string, unknown> | null
  qa_record_id?: number
  evidence_status?: string | null
  risk_level?: string | null
  /** 阶段 5：历史会话可回放路由决策与节点轨迹（旧记录为空） */
  route?: RouteDecision | null
  agent_runs?: AgentRun[]
  verify_passed?: boolean | null
  verify_notes?: string[]
  retrieval_logs?: Array<{ agent_name: string | null; final_count: number; elapsed_ms: number }>
}

/** 一个专业智能体及其授权分类范围 */
export interface AgentProfileInfo {
  agent: string
  label: string
  node: string
  description: string
  scope: string[]
  scope_label: string
  status_message: string
}

/** 问答服务自检信息 */
export interface QaServiceInfo {
  llm_model: string
  llm_configured: boolean
  llm_base_url: string
  llm_temperature: number
  llm_timeout_seconds: number
  llm_reasoning_effort: string | null
  circuit: { failures: number; opened: boolean; cooldown_remaining: number }
  retrieval_final_top_k: number
  retrieval_rrf_k: number
  min_evidence_score: number
  rerank_enabled: boolean
  // ---- 阶段 5 ----
  agents: AgentProfileInfo[]
  agent_limits: {
    max_steps: number
    max_llm_calls: number
    timeout_seconds: number
    max_retries: number
    max_concurrency: number
    max_input_chars: number
  }
  simple_path_enabled: boolean
  graph_nodes: string[]
  node_labels: Record<string, string>
}

// =============================================================================
// 普通请求
// =============================================================================

export function askOnce(payload: AskPayload): Promise<AskResult> {
  return request.post<AskResult>('/qa/ask', payload, { timeout: 300_000 })
}

export function fetchRunTrace(runId: string): Promise<TraceEvent[]> {
  return request.get<TraceEvent[]>(`/qa/runs/${encodeURIComponent(runId)}/trace`)
}

export function fetchConversations(params: {
  page?: number
  page_size?: number
  keyword?: string
}): Promise<PageData<ConversationItem>> {
  return request.get<PageData<ConversationItem>>('/qa/conversations', { params })
}

export function fetchConversationMessages(conversationId: number): Promise<ConversationMessage[]> {
  return request.get<ConversationMessage[]>(`/qa/conversations/${conversationId}/messages`)
}

export function renameConversation(conversationId: number, title: string): Promise<ConversationItem> {
  return request.patch<ConversationItem>(`/qa/conversations/${conversationId}`, { title })
}

export function deleteConversation(conversationId: number): Promise<{ conversation_id: number }> {
  return request.delete<{ conversation_id: number }>(`/qa/conversations/${conversationId}`, {
    data: { confirm: true },
  })
}

export function submitFeedback(
  qaRecordId: number,
  payload: { rating: 'like' | 'dislike'; reason_code?: string | null; comment?: string | null },
): Promise<{ qa_record_id: number; rating: string }> {
  return request.post(`/qa/records/${qaRecordId}/feedback`, payload)
}

export function fetchServiceInfo(): Promise<QaServiceInfo> {
  return request.get<QaServiceInfo>('/qa/service-info')
}

export function fetchHints(): Promise<{
  disclaimer: string
  high_risk_notice: string
  evidence_labels: Record<string, string>
}> {
  return request.get('/qa/hints')
}

/** 我的反馈记录 */
export interface MyFeedbackItem {
  id: number
  qa_record_id: number
  rating: 'like' | 'dislike'
  reason_code: string | null
  comment: string | null
  handled: boolean
  handled_at: string | null
  created_at: string | null
  question: string
  category: string
}

/** 分页获取本人提交过的反馈（后端按当前登录用户过滤） */
export function fetchMyFeedback(params: {
  page?: number
  page_size?: number
}): Promise<PageData<MyFeedbackItem>> {
  return request.get<PageData<MyFeedbackItem>>('/qa/my/feedback', { params })
}

// =============================================================================
// SSE 流式问答
// =============================================================================

/** 流式回调。事件只包含过程状态与回答正文，服务端不会下发模型推理内容。 */
export interface AskStreamHandlers {
  onStatus?: (payload: {
    stage: string
    message: string
    node?: string
    label?: string
    agent?: string
    detail?: string
    [key: string]: unknown
  }) => void
  onChunk?: (content: string) => void
  onTrace?: (event: TraceEvent) => void
  onFinal?: (result: AskResult) => void
  onError?: (error: Error) => void
}

export interface AskStreamHandle {
  abort: () => void
  done: Promise<void>
}

/** 解析 SSE 事件块 */
function parseBlock(block: string): { event: string; data: string } | null {
  const lines = block.split('\n')
  let event = 'message'
  const dataLines: string[] = []
  for (const line of lines) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''))
  }
  if (dataLines.length === 0) return null
  return { event, data: dataLines.join('\n') }
}

/**
 * 打开问答流。
 *
 * 使用 fetch + ReadableStream 而非原生 EventSource：
 * 问答接口是 POST 且需要携带 JWT，原生 EventSource 两者都不支持。
 */
export function askStream(payload: AskPayload, handlers: AskStreamHandlers): AskStreamHandle {
  const controller = new AbortController()
  const baseUrl = import.meta.env.VITE_API_BASE_URL || '/api/v1'

  const done = (async () => {
    let response: Response
    try {
      response = await fetch(`${baseUrl}/qa/ask/stream`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          Authorization: `Bearer ${getAccessToken()}`,
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      })
    } catch (error) {
      if ((error as Error).name === 'AbortError') return
      handlers.onError?.(new ApiError('无法连接问答服务，请确认后端已启动', BizCode.DEPENDENCY_ERROR, 0))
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
        /* 响应体不是 JSON，保留默认说明 */
      }
      handlers.onError?.(new ApiError(message, code, response.status))
      return
    }
    if (!response.body) {
      handlers.onError?.(new ApiError('当前浏览器不支持流式响应', BizCode.INTERNAL_ERROR, response.status))
      return
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    const dispatch = (block: string) => {
      const parsed = parseBlock(block)
      if (!parsed) return
      let data: unknown = null
      try {
        data = JSON.parse(parsed.data)
      } catch {
        data = parsed.data
      }
      if (parsed.event === 'status') {
        handlers.onStatus?.(
          (data ?? {}) as { stage: string; message: string; node?: string; label?: string },
        )
      } else if (parsed.event === 'chunk') {
        const content = (data as { content?: string } | null)?.content ?? ''
        if (content) handlers.onChunk?.(content)
      } else if (parsed.event === 'trace') {
        handlers.onTrace?.(data as TraceEvent)
      } else if (parsed.event === 'final') {
        handlers.onFinal?.(data as AskResult)
      } else if (parsed.event === 'error') {
        const message = (data as { message?: string } | null)?.message ?? '问答处理失败'
        handlers.onError?.(new ApiError(message, BizCode.LLM_ERROR, 200))
      }
    }

    try {
      for (;;) {
        const { value, done: finished } = await reader.read()
        if (finished) break
        buffer += decoder.decode(value, { stream: true })
        let boundary = buffer.indexOf('\n\n')
        while (boundary !== -1) {
          dispatch(buffer.slice(0, boundary))
          buffer = buffer.slice(boundary + 2)
          boundary = buffer.indexOf('\n\n')
        }
      }
      if (buffer.trim()) dispatch(buffer)
    } catch (error) {
      if ((error as Error).name === 'AbortError') return
      handlers.onError?.(error as Error)
    } finally {
      reader.releaseLock()
    }
  })()

  return { abort: () => controller.abort(), done }
}
