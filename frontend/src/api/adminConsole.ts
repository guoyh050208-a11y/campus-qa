/**
 * 管理端控制台接口：问答记录、用户反馈、审计日志、系统参数与运行统计。
 *
 * 所有接口都走后端 `/api/v1/admin/*`，权限点由后端校验；
 * 前端只根据权限决定是否展示入口，不构成权限边界。
 */

import { request } from '@/api/http'
import type { PageData } from '@/types/api'

// ------------------------------ 问答记录 ------------------------------

export interface QaRecordItem {
  id: number
  user_id: number | null
  user_label: string
  conversation_id: number | null
  request_id: string | null
  question: string
  category: string | null
  risk_level: string
  is_cross_domain: boolean
  route_agents: string[]
  answer_status: string
  evidence_status: string | null
  verify_passed: boolean | null
  retrieval_ms: number
  generation_ms: number
  total_ms: number
  llm_calls: number
  model_name: string | null
  agent_steps: number
  has_feedback: boolean
  created_at: string
}

export interface QaRetrievalRef {
  id: number
  chunk_id: number | null
  document_id: number | null
  score: number
  rank: number
  doc_title: string | null
  department: string | null
  page_number: number | null
}

export interface QaRunItem {
  node: string
  label: string
  status: string
  elapsed_ms: number
  llm_calls: number
  detail: string
}

export interface QaFeedbackBrief {
  id: number
  rating: string
  reason_code: string | null
  comment: string | null
  handled: boolean
  handled_at: string | null
  created_at: string
}

export interface QaRecordDetail extends QaRecordItem {
  answer: string | null
  normalized_question: string | null
  route_decision: Record<string, unknown> | null
  verify_notes: unknown[]
  refs: QaRetrievalRef[]
  runs: QaRunItem[]
  feedbacks: QaFeedbackBrief[]
}

export interface QaRecordQuery {
  page?: number
  page_size?: number
  keyword?: string
  category?: string
  risk_level?: string
  answer_status?: string
  evidence_status?: string
  user_id?: number
  is_cross_domain?: boolean
  has_feedback?: boolean
  date_from?: string
  date_to?: string
}

export function fetchQaRecords(query: QaRecordQuery): Promise<PageData<QaRecordItem>> {
  return request.get<PageData<QaRecordItem>>('/admin/qa-records', { params: query })
}

export function fetchQaRecordDetail(id: number): Promise<QaRecordDetail> {
  return request.get<QaRecordDetail>(`/admin/qa-records/${id}`)
}

// ------------------------------ 用户反馈 ------------------------------

export interface FeedbackListItem {
  id: number
  qa_record_id: number
  user_id: number | null
  user_label: string
  rating: string
  reason_code: string | null
  comment: string | null
  handled: boolean
  handled_by: number | null
  handled_at: string | null
  created_at: string
  question: string
  category: string
}

export interface FeedbackSummary {
  total: number
  like: number
  dislike: number
  handled: number
  unhandled: number
  satisfaction_rate: number
  by_reason: { code: string; count: number }[]
}

export interface FeedbackQuery {
  page?: number
  page_size?: number
  rating?: string
  handled?: boolean
  reason_code?: string
  keyword?: string
  date_from?: string
  date_to?: string
}

export function fetchFeedbackList(query: FeedbackQuery): Promise<PageData<FeedbackListItem>> {
  return request.get<PageData<FeedbackListItem>>('/admin/feedback', { params: query })
}

export function fetchFeedbackSummary(): Promise<FeedbackSummary> {
  return request.get<FeedbackSummary>('/admin/feedback/summary')
}

export function handleFeedback(
  id: number,
  payload: { handled: boolean; note?: string | null },
): Promise<FeedbackListItem> {
  return request.patch<FeedbackListItem>(`/admin/feedback/${id}`, payload)
}

// ------------------------------ 审计日志 ------------------------------

export interface AuditLogItem {
  id: number
  actor_id: number | null
  actor_username: string | null
  action: string
  target_type: string | null
  target_id: string | null
  detail: Record<string, unknown> | null
  ip: string | null
  request_id: string | null
  result: string
  created_at: string
}

export interface AuditQuery {
  page?: number
  page_size?: number
  action?: string
  actor?: string
  result?: string
  keyword?: string
  date_from?: string
  date_to?: string
}

export function fetchAuditLogs(query: AuditQuery): Promise<PageData<AuditLogItem>> {
  return request.get<PageData<AuditLogItem>>('/admin/audit-logs', { params: query })
}

export function fetchAuditActions(): Promise<string[]> {
  return request.get<string[]>('/admin/audit-logs/actions')
}

// ------------------------------ 分类与部门目录 ------------------------------

export interface CatalogCategory {
  code: string
  label: string
  total: number
  active: number
  inactive: number
}

export interface CatalogDepartment {
  name: string
  total: number
  active: number
  inactive: number
}

export interface CatalogSnapshot {
  categories: CatalogCategory[]
  departments: CatalogDepartment[]
  effective_statuses: { code: string; count: number }[]
  index_statuses: { code: string; count: number }[]
}

export function fetchCatalog(): Promise<CatalogSnapshot> {
  return request.get<CatalogSnapshot>('/admin/catalog')
}

// ------------------------------ 系统参数 ------------------------------

export interface ConfigItem {
  key: string
  label: string
  value: unknown
  note?: string
}

export interface ConfigGroup {
  group: string
  label: string
  items: ConfigItem[]
}

export interface SystemConfigSnapshot {
  app_env: string
  app_version: string
  groups: ConfigGroup[]
  secrets: { key: string; label: string; configured: boolean }[]
  components: { name: string; status: string; detail: string; latency_ms: number }[]
}

export function fetchSystemConfig(): Promise<SystemConfigSnapshot> {
  return request.get<SystemConfigSnapshot>('/admin/system/config')
}

// ------------------------------ 运行统计 ------------------------------

export interface StatsOverview {
  generated_at: string
  knowledge: {
    documents: number
    effective_documents: number
    indexed_documents: number
    failed_documents: number
    chunks: number
  }
  qa: {
    total: number
    answered: number
    refused: number
    failed: number
    last_24h: number
    last_7d: number
    cross_domain: number
    avg_total_ms: number
    avg_retrieval_ms: number
    avg_generation_ms: number
    avg_verify_ms: number
    max_total_ms: number
    llm_calls: number
    p95_total_ms: number
  }
  retrieval: {
    queries: number
    avg_dense_top_k: number
    avg_sparse_top_k: number
    avg_fused_count: number
    avg_final_count: number
    avg_elapsed_ms: number
    max_elapsed_ms: number
    rerank_used: number
    by_agent: { agent: string; count: number }[]
  }
  feedback: FeedbackSummary
  conversations: { total: number; active: number; deleted: number }
  verification: { passed: number; failed: number; unchecked: number }
  agents: { agent: string; runs: number; avg_total_ms: number; avg_steps: number }[]
  route_sources: { code: string; count: number }[]
  answer_statuses: { code: string; count: number }[]
  evidence_statuses: { code: string; count: number }[]
  categories: { code: string; count: number }[]
  risk_levels: { code: string; count: number }[]
  recent_questions: {
    id: number
    question: string
    category: string
    answer_status: string
    created_at: string | null
  }[]
}

export function fetchStatsOverview(): Promise<StatsOverview> {
  return request.get<StatsOverview>('/admin/stats/overview')
}

// ------------------------------ 展示用字典 ------------------------------

/** 审计操作编码 → 中文说明（与后端 AuditAction 保持一致） */
export const AUDIT_ACTION_LABELS: Record<string, string> = {
  'user.register': '用户注册',
  'user.login': '用户登录',
  'user.login_failed': '登录失败',
  'user.logout': '退出登录',
  'user.refresh_token': '刷新令牌',
  'user.password_changed': '修改密码',
  'user.profile_updated': '更新个人资料',
  'admin.user_status_updated': '修改用户状态',
  'admin.user_roles_updated': '调整用户角色',
  'admin.user_created': '创建用户',
  'document.uploaded': '上传文档',
  'document.indexed': '文档索引完成',
  'document.status_updated': '修改文档生效状态',
  'document.deleted': '删除文档',
  'feedback.handled': '处理用户反馈',
  'system.config_updated': '修改系统配置',
}

/** 管理端侧边导航（顺序即展示顺序，权限点为空表示仅需管理端身份） */
export interface AdminNavItem {
  name: string
  path: string
  title: string
  permission: string
  description: string
}

export const ADMIN_NAV: AdminNavItem[] = [
  {
    name: 'admin-home',
    path: '/admin',
    title: '管理概览',
    permission: 'stats:read',
    description: '知识库与问答运行情况',
  },
  {
    name: 'admin-stats',
    path: '/admin/stats',
    title: '检索与模型统计',
    permission: 'stats:read',
    description: '检索召回、模型耗时与调用量',
  },
  {
    name: 'admin-users',
    path: '/admin/users',
    title: '用户管理',
    permission: 'user:read',
    description: '账号、角色与状态',
  },
  {
    name: 'admin-documents',
    path: '/admin/documents',
    title: '知识文档',
    permission: 'document:read',
    description: '上传、解析状态、版本与生效状态',
  },
  {
    name: 'admin-catalog',
    path: '/admin/catalog',
    title: '分类与部门',
    permission: 'document:read',
    description: '分类归属与归口部门分布',
  },
  {
    name: 'admin-qa-records',
    path: '/admin/qa-records',
    title: '问答记录',
    permission: 'qa:read_all',
    description: '提问、路由、引用与核验',
  },
  {
    name: 'admin-feedback',
    path: '/admin/feedback',
    title: '用户反馈',
    permission: 'feedback:read',
    description: '点赞点踩与处理跟进',
  },
  {
    name: 'admin-audit',
    path: '/admin/audit-logs',
    title: '审计日志',
    permission: 'audit:read',
    description: '关键操作留痕',
  },
  {
    name: 'admin-system',
    path: '/admin/system',
    title: '系统参数',
    permission: 'config:read',
    description: '模型、检索、解析与隐私配置',
  },
]
