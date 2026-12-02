/** 系统类接口：系统信息与健康检查。 */

import { request } from '@/api/http'
import type { HealthReport, SystemMeta } from '@/types/api'

/** 学生端可见的公开资料概览（只统计已生效资料） */
export interface KnowledgeCategoryCount {
  code: string
  label: string
  documents: number
}

export interface KnowledgeOverview {
  documents: number
  chunks: number
  categories: KnowledgeCategoryCount[]
  departments: string[]
  updated_at: string | null
}

/** 获取系统基础信息（模型名、是否已配置 Key、免责声明等） */
export function fetchSystemMeta(): Promise<SystemMeta> {
  return request.get<SystemMeta>('/meta')
}

/** 依赖组件健康检查（MySQL / Redis / Milvus 等） */
export function fetchHealth(): Promise<HealthReport> {
  return request.get<HealthReport>('/health')
}

/** 公开资料概览：首页展示「已收录多少可检索资料」 */
export function fetchKnowledgeOverview(): Promise<KnowledgeOverview> {
  return request.get<KnowledgeOverview>('/meta/knowledge')
}
