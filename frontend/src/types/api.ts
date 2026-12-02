/**
 * 后端统一响应结构，与 backend/app/core/response.py 保持一致。
 */

/** 统一响应体 */
export interface ApiResponse<T = unknown> {
  code: number
  message: string
  data: T | null
  request_id: string | null
}

/** 分页元信息 */
export interface PageMeta {
  page: number
  page_size: number
  total: number
  pages: number
}

/** 分页数据 */
export interface PageData<T> {
  items: T[]
  meta: PageMeta
}

/** 业务状态码，与后端 BizCode 对应 */
export const BizCode = {
  OK: 0,
  PARAM_ERROR: 40000,
  UNAUTHORIZED: 40100,
  TOKEN_EXPIRED: 40101,
  INVALID_CREDENTIALS: 40102,
  FORBIDDEN: 40300,
  NOT_FOUND: 40400,
  CONFLICT: 40900,
  RATE_LIMITED: 42900,
  INTERNAL_ERROR: 50000,
  DEPENDENCY_ERROR: 50300,
  TIMEOUT: 50400,
  DOCUMENT_ERROR: 51000,
  UNSUPPORTED_FILE_TYPE: 51001,
  FILE_TOO_LARGE: 51002,
  PARSE_ERROR: 51003,
  INDEX_ERROR: 52000,
  RETRIEVAL_ERROR: 53000,
  LLM_ERROR: 54000,
  LLM_CIRCUIT_OPEN: 54001,
  AGENT_ERROR: 55000,
  AGENT_LIMIT_EXCEEDED: 55001,
  INSUFFICIENT_EVIDENCE: 56000,
} as const

/** 系统基础信息（GET /api/v1/meta） */
export interface SystemMeta {
  app: string
  version: string
  env: string
  llm_model: string
  llm_configured: boolean
  embedding_model: string
  embedding_device: string
  milvus_collection: string
  milvus_sdk_installed: boolean
  retrieval_final_top_k: number
  agent_max_steps: number
  disclaimer: string
}

/** 单组件健康状态 */
export interface ComponentHealth {
  name: string
  status: 'ok' | 'failed' | 'skipped'
  detail: string
  latency_ms: number
}

/** 健康报告 */
export interface HealthReport {
  status: 'ok' | 'degraded' | 'unhealthy'
  app: string
  version: string
  env: string
  failed_components: string[]
  components: ComponentHealth[]
}

// =============================================================================
// 用户与认证（与 backend/app/schemas/user.py、auth.py 对应）
// =============================================================================

/** 账号状态 */
export type UserStatus = 'active' | 'disabled' | 'locked'

/** 角色简要信息 */
export interface RoleBrief {
  id: number
  code: string
  name: string
  description: string
}

/** 角色详情（含权限点） */
export interface RoleDetail extends RoleBrief {
  is_builtin: boolean
  permissions: string[]
}

/** 用户资料 */
export interface UserProfile {
  id: number
  username: string
  email: string | null
  real_name: string | null
  student_no: string | null
  college: string | null
  major: string | null
  grade: string | null
  status: UserStatus
  is_superuser: boolean
  roles: RoleBrief[]
  last_login_at: string | null
  created_at: string
}

/** 管理端用户列表项 */
export interface UserAdminItem extends UserProfile {
  last_login_ip: string | null
}

/** 登录返回的令牌信息 */
export interface TokenResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  expires_at: string
}

/** 登录/刷新返回的完整结果 */
export interface LoginResult {
  token: TokenResponse
  user: UserProfile
  permissions: string[]
}

/** 当前用户权限概览（GET /auth/me/permissions） */
export interface MyPermissions {
  permissions: string[]
  roles: string[]
  is_superuser: boolean
  is_admin: boolean
}

/** 注册请求 */
export interface RegisterPayload {
  username: string
  password: string
  email?: string | null
  real_name?: string | null
  student_no?: string | null
  college?: string | null
  major?: string | null
  grade?: string | null
}

/** 修改个人资料请求 */
export interface UpdateProfilePayload {
  email?: string | null
  real_name?: string | null
  college?: string | null
  major?: string | null
  grade?: string | null
}

/** 用户统计（管理端） */
export interface UserStatistics {
  total: number
  active: number
  disabled: number
  locked: number
}

// =============================================================================
// 权限点常量（与 backend/app/core/permissions.py 保持一致）
// 仅用于前端控制入口显隐，真实校验始终在后端
// =============================================================================

export const Permission = {
  QA_ASK: 'qa:ask',
  QA_HISTORY: 'qa:history',
  QA_FEEDBACK: 'qa:feedback',
  QA_READ_ALL: 'qa:read_all',
  DOCUMENT_READ: 'document:read',
  DOCUMENT_UPLOAD: 'document:upload',
  DOCUMENT_MANAGE: 'document:manage',
  PROFILE_READ: 'profile:read',
  PROFILE_UPDATE: 'profile:update',
  PROFILE_PASSWORD: 'profile:password',
  USER_READ: 'user:read',
  USER_MANAGE: 'user:manage',
  ROLE_READ: 'role:read',
  ROLE_MANAGE: 'role:manage',
  FEEDBACK_READ: 'feedback:read',
  STATS_READ: 'stats:read',
  CONFIG_READ: 'config:read',
  CONFIG_MANAGE: 'config:manage',
  AUDIT_READ: 'audit:read',
} as const
