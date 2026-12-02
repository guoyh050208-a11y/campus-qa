/** 管理端知识文档接口。 */

import { request } from '@/api/http'
import type { PageData } from '@/types/api'

/** 文档列表项 */
export interface DocumentItem {
  id: number
  title: string
  category: string
  department: string | null
  current_version: string
  effective_status: string
  published_at: string | null
  effective_from: string | null
  effective_to: string | null
  doc_number: string | null
  source_url: string | null
  summary: string | null
  file_name: string | null
  file_type: string | null
  file_size: number
  content_hash: string | null
  supersedes_document_id: number | null
  parent_document_id: number | null
  source_item_no: number | null
  page_count: number
  char_count: number
  chunk_count: number
  index_status: string
  index_error: string | null
  indexed_at: string | null
  uploaded_by: number | null
  created_at: string
  updated_at: string
}

/** 索引任务 */
export interface IndexTaskItem {
  id: number
  document_id: number
  task_type: string
  status: string
  progress: number
  stage: string | null
  total_chunks: number
  done_chunks: number
  error_message: string | null
  started_at: string | null
  finished_at: string | null
  created_at: string
}

/** 文档详情 */
export interface DocumentDetail extends DocumentItem {
  latest_task: IndexTaskItem | null
}

/** 索引结果摘要 */
export interface IndexOutcome {
  document_id: number
  task_id: number
  chunk_count: number
  vector_count: number
  page_count: number
  char_count: number
  elapsed_ms: number
  warnings: string[]
  headings: string[]
}

/** 上传结果 */
export interface UploadResult {
  document: DocumentDetail
  index_result: IndexOutcome | null
  message: string
}

export interface PublishRevisionResult {
  document: DocumentDetail
  superseded_document_id: number
  warning: string | null
}

/** 文档版本 */
export interface VersionItem {
  id: number
  document_id: number
  version: string
  file_name: string | null
  file_size: number
  changelog: string | null
  published_at: string | null
  effective_from: string | null
  effective_to: string | null
  effective_status: string
  is_current: boolean
  created_by: number | null
  created_at: string
}

/** 知识分块 */
export interface ChunkItem {
  id: number
  document_id: number
  version: string
  chunk_index: number
  content: string
  char_count: number
  heading: string | null
  page_number: number | null
  vector_id: string | null
  created_at: string
}

/** 知识库统计 */
export interface KnowledgeStatistics {
  documents: number
  effective_documents: number
  chunks: number
  indexed_documents: number
  effective_status_distribution: Record<string, number>
  index_status_distribution: Record<string, number>
  categories: { code: string; label: string }[]
  vector_row_count: number
}

/** 向量库自检信息 */
export interface VectorStoreInfo {
  collection: string
  exists: boolean
  row_count: number
  dimension: number
  fields: { name: string; type: string; params: Record<string, unknown> }[]
  functions: {
    name: string
    type: string
    input_field_names: string[]
    output_field_names: string[]
  }[]
  index_types: Record<string, string>
  embedding_model: string
  embedding_device: string
}

/** 检索预览命中 */
export interface RetrievalHit {
  chunk_id: number
  document_id: number
  score: number
  rank: number
  channel: string
  content: string
  title: string
  department: string
  category: string
  page_number: number
  heading: string
  effective_status: string
  version: string
  source_url: string
}

/** 检索预览结果 */
export interface RetrievalPreviewResult {
  query: string
  filter_expr: string
  dense_hits: RetrievalHit[]
  sparse_hits: RetrievalHit[]
  fused_hits: RetrievalHit[]
  elapsed_ms: number
}

export interface DocumentListQuery {
  page?: number
  page_size?: number
  keyword?: string
  category?: string
  department?: string
  effective_status?: string
  index_status?: string
}

export function fetchDocuments(query: DocumentListQuery): Promise<PageData<DocumentItem>> {
  return request.get<PageData<DocumentItem>>('/admin/documents', { params: query })
}

export function fetchDocumentDetail(id: number): Promise<DocumentDetail> {
  return request.get<DocumentDetail>(`/admin/documents/${id}`)
}

export function fetchVersions(id: number): Promise<VersionItem[]> {
  return request.get<VersionItem[]>(`/admin/documents/${id}/versions`)
}

export function fetchChunks(id: number, page = 1, pageSize = 10): Promise<PageData<ChunkItem>> {
  return request.get<PageData<ChunkItem>>(`/admin/documents/${id}/chunks`, {
    params: { page, page_size: pageSize },
  })
}

export function fetchStatistics(): Promise<KnowledgeStatistics> {
  return request.get<KnowledgeStatistics>('/admin/documents/statistics')
}

export function fetchVectorStoreInfo(): Promise<VectorStoreInfo> {
  return request.get<VectorStoreInfo>('/admin/documents/vector-store')
}

export function fetchIndexTasks(params: {
  page?: number
  page_size?: number
  document_id?: number
  status?: string
}): Promise<PageData<IndexTaskItem>> {
  return request.get<PageData<IndexTaskItem>>('/admin/documents/tasks/list', { params })
}

export function fetchTaskProgress(taskId: number): Promise<Record<string, unknown>> {
  return request.get<Record<string, unknown>>(`/admin/documents/tasks/${taskId}`)
}

/** 上传文档（multipart/form-data） */
export function uploadDocument(
  formData: FormData,
  onProgress?: (percent: number) => void,
): Promise<UploadResult> {
  return request.post<UploadResult>('/admin/documents/upload', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    // 索引耗时较长（解析 + 向量化），放宽超时
    timeout: 300_000,
    onUploadProgress: (event) => {
      if (onProgress && event.total) {
        onProgress(Math.round((event.loaded / event.total) * 100))
      }
    },
  })
}

export function uploadRevision(id: number, formData: FormData): Promise<UploadResult> {
  return request.post<UploadResult>(`/admin/documents/${id}/revisions/upload`, formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 300_000,
  })
}

export function publishRevision(id: number, reason: string): Promise<PublishRevisionResult> {
  return request.post<PublishRevisionResult>(`/admin/documents/${id}/publish`, { reason })
}

export function updateDocument(
  id: number,
  payload: Record<string, unknown>,
): Promise<DocumentDetail> {
  return request.put<DocumentDetail>(`/admin/documents/${id}`, payload)
}

export function updateDocumentStatus(
  id: number,
  effectiveStatus: string,
  reason?: string,
): Promise<DocumentDetail> {
  return request.patch<DocumentDetail>(`/admin/documents/${id}/status`, {
    effective_status: effectiveStatus,
    reason,
  })
}

export function reindexDocument(id: number): Promise<IndexOutcome> {
  return request.post<IndexOutcome>(`/admin/documents/${id}/reindex`, undefined, {
    timeout: 300_000,
  })
}

export function deleteDocument(
  id: number,
  reason?: string,
): Promise<{
  document_id: number
  title: string
  removed_vectors: number
  removed_chunks: number
  file_deleted: boolean
}> {
  return request.delete(`/admin/documents/${id}`, {
    data: { confirm: true, reason },
    timeout: 120_000,
  })
}

export function retrievalPreview(payload: {
  query: string
  category?: string
  department?: string
  document_id?: number
  include_inactive?: boolean
  final_top_k?: number
}): Promise<RetrievalPreviewResult> {
  return request.post<RetrievalPreviewResult>('/admin/documents/retrieval-preview', payload, {
    timeout: 120_000,
  })
}
