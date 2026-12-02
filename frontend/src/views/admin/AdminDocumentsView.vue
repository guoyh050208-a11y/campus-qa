<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'

import * as docApi from '@/api/documents'
import type {
  ChunkItem,
  DocumentItem,
  IndexTaskItem,
  KnowledgeStatistics,
  VectorStoreInfo,
  VersionItem,
} from '@/api/documents'
import { ApiError } from '@/api/http'

/** 分类选项（与后端 CATEGORY_CHOICES 一致） */
const CATEGORY_OPTIONS = [
  { code: 'academic', label: '教务与学籍' },
  { code: 'student_affairs', label: '奖助与评优' },
  { code: 'campus_life', label: '宿舍与后勤' },
  { code: 'notice', label: '通知与办事指南' },
  { code: 'safety', label: '安全与防范' },
  { code: 'common', label: '学生通用制度' },
]

const EFFECTIVE_OPTIONS = [
  { code: 'draft', label: '草稿' },
  { code: 'effective', label: '生效中' },
  { code: 'superseded', label: '已被替代' },
  { code: 'expired', label: '已过期' },
  { code: 'disabled', label: '已停用' },
]

const INDEX_OPTIONS = [
  { code: 'pending', label: '待索引' },
  { code: 'parsing', label: '解析中' },
  { code: 'chunking', label: '分块中' },
  { code: 'embedding', label: '向量化中' },
  { code: 'indexed', label: '已索引' },
  { code: 'failed', label: '索引失败' },
]

// ------------------------------ 列表状态 ------------------------------

const loading = ref(false)
const errorText = ref('')
const items = ref<DocumentItem[]>([])
const total = ref(0)

const query = reactive({
  page: 1,
  page_size: 10,
  keyword: '',
  category: '',
  effective_status: '',
  index_status: '',
})

const statistics = ref<KnowledgeStatistics | null>(null)
const vectorInfo = ref<VectorStoreInfo | null>(null)

// ------------------------------ 上传 ------------------------------

const uploadDialogVisible = ref(false)
const uploading = ref(false)
const uploadPercent = ref(0)
const selectedFile = ref<File | null>(null)
const formRef = ref()
const revisionVisible = ref(false)
const revisionUploading = ref(false)
const revisionSource = ref<DocumentItem | null>(null)
const revisionFile = ref<File | null>(null)
const revisionForm = reactive({ version: '', changelog: '', published_at: '' })
const metadataVisible = ref(false)
const metadataSaving = ref(false)
const metadataTarget = ref<DocumentItem | null>(null)
const metadataForm = reactive({ title: '', category: '', department: '', doc_number: '', source_url: '', summary: '', published_at: '', effective_from: '', effective_to: '' })

const uploadForm = reactive({
  title: '',
  category: 'notice',
  department: '',
  version: 'v1.0',
  effective_status: 'draft',
  published_at: '',
  doc_number: '',
  source_url: '',
  summary: '',
  auto_index: true,
  allow_duplicate: false,
})

const uploadRules = {
  category: [{ required: true, message: '请选择业务分类', trigger: 'change' }],
}

/** 上传结果摘要（含解析告警与识别到的章节） */
const lastOutcome = ref<{
  title: string
  chunk_count: number
  vector_count: number
  page_count: number
  elapsed_ms: number
  warnings: string[]
  headings: string[]
} | null>(null)

/** 上传结果对话框：由「是否有结果」决定显隐 */
const lastOutcomeDialog = computed({
  get: () => lastOutcome.value !== null,
  set: (value: boolean) => {
    if (!value) lastOutcome.value = null
  },
})

// ------------------------------ 详情抽屉 ------------------------------

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<docApi.DocumentDetail | null>(null)
const versions = ref<VersionItem[]>([])
const chunks = ref<ChunkItem[]>([])
const chunkTotal = ref(0)
const chunkPage = ref(1)
const activeDetailTab = ref('chunks')

// ------------------------------ 任务轮询 ------------------------------

const tasks = ref<IndexTaskItem[]>([])
let pollTimer: number | null = null

// ------------------------------ 检索预览 ------------------------------

const previewQuery = ref('')
const previewLoading = ref(false)
const previewResult = ref<docApi.RetrievalPreviewResult | null>(null)
const previewTarget = ref<DocumentItem | null>(null)

// ------------------------------ 数据加载 ------------------------------

async function loadDocuments() {
  loading.value = true
  errorText.value = ''
  try {
    const params: Record<string, unknown> = { page: query.page, page_size: query.page_size }
    if (query.keyword) params.keyword = query.keyword
    if (query.category) params.category = query.category
    if (query.effective_status) params.effective_status = query.effective_status
    if (query.index_status) params.index_status = query.index_status

    const result = await docApi.fetchDocuments(params)
    items.value = result.items
    total.value = result.meta.total
  } catch (error) {
    errorText.value = error instanceof ApiError ? error.message : '加载失败'
  } finally {
    loading.value = false
  }
}

async function loadSidePanels() {
  try {
    statistics.value = await docApi.fetchStatistics()
  } catch {
    statistics.value = null
  }
  try {
    vectorInfo.value = await docApi.fetchVectorStoreInfo()
  } catch {
    vectorInfo.value = null
  }
  try {
    const result = await docApi.fetchIndexTasks({ page: 1, page_size: 5 })
    tasks.value = result.items
  } catch {
    tasks.value = []
  }
}

function resetQuery() {
  query.keyword = ''
  query.category = ''
  query.effective_status = ''
  query.index_status = ''
  query.page = 1
  void loadDocuments()
}

// ------------------------------ 上传 ------------------------------

function openUpload() {
  uploadForm.title = ''
  uploadForm.department = ''
  uploadForm.version = 'v1.0'
  uploadForm.effective_status = 'draft'
  uploadForm.published_at = ''
  uploadForm.doc_number = ''
  uploadForm.source_url = ''
  uploadForm.summary = ''
  uploadForm.auto_index = true
  uploadForm.allow_duplicate = false
  selectedFile.value = null
  uploadPercent.value = 0
  lastOutcome.value = null
  uploadDialogVisible.value = true
}

function handleFileChange(file: { raw?: File }) {
  selectedFile.value = file.raw ?? null
  if (!uploadForm.title && file.raw) {
    uploadForm.title = file.raw.name.replace(/\.[^.]+$/, '')
  }
}

async function submitUpload() {
  if (!selectedFile.value) {
    ElMessage.warning('请先选择要上传的文件')
    return
  }
  const valid = await formRef.value?.validate().catch(() => false)
  if (!valid) return

  const formData = new FormData()
  formData.append('file', selectedFile.value)
  formData.append('category', uploadForm.category)
  formData.append('version', uploadForm.version || 'v1.0')
  formData.append('effective_status', uploadForm.effective_status)
  formData.append('auto_index', String(uploadForm.auto_index))
  formData.append('allow_duplicate', String(uploadForm.allow_duplicate))
  if (uploadForm.title) formData.append('title', uploadForm.title)
  if (uploadForm.department) formData.append('department', uploadForm.department)
  if (uploadForm.published_at) formData.append('published_at', uploadForm.published_at)
  if (uploadForm.doc_number) formData.append('doc_number', uploadForm.doc_number)
  if (uploadForm.source_url) formData.append('source_url', uploadForm.source_url)
  if (uploadForm.summary) formData.append('summary', uploadForm.summary)

  uploading.value = true
  uploadPercent.value = 0
  try {
    const result = await docApi.uploadDocument(formData, (percent) => {
      uploadPercent.value = percent
    })
    ElMessage.success(result.message || '上传成功')

    if (result.index_result) {
      lastOutcome.value = {
        title: result.document.title,
        chunk_count: result.index_result.chunk_count,
        vector_count: result.index_result.vector_count,
        page_count: result.index_result.page_count,
        elapsed_ms: result.index_result.elapsed_ms,
        warnings: result.index_result.warnings,
        headings: result.index_result.headings,
      }
    }

    uploadDialogVisible.value = false
    await Promise.all([loadDocuments(), loadSidePanels()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '上传失败')
  } finally {
    uploading.value = false
  }
}

function openRevision(row: DocumentItem) {
  if (row.parent_document_id || row.source_item_no) {
    ElMessage.warning('学生手册拆分规定需通过手册清单更新，不能作为普通文件替换')
    return
  }
  revisionSource.value = row
  revisionFile.value = null
  revisionForm.version = ''
  revisionForm.changelog = ''
  revisionForm.published_at = ''
  revisionVisible.value = true
}

function handleRevisionFileChange(file: { raw?: File }) {
  revisionFile.value = file.raw ?? null
}

async function submitRevision() {
  if (!revisionSource.value || !revisionFile.value || !revisionForm.version.trim() || !revisionForm.changelog.trim()) {
    ElMessage.warning('请选择新版文件，并填写版本号与修订说明')
    return
  }
  const data = new FormData()
  data.append('file', revisionFile.value)
  data.append('version', revisionForm.version.trim())
  data.append('changelog', revisionForm.changelog.trim())
  if (revisionForm.published_at) data.append('published_at', revisionForm.published_at)
  revisionUploading.value = true
  try {
    const result = await docApi.uploadRevision(revisionSource.value.id, data)
    revisionVisible.value = false
    ElMessage.success(`新版已作为草稿入库（ID ${result.document.id}），请补全新版文号和来源、核对分块与检索后发布`)
    await Promise.all([loadDocuments(), loadSidePanels()])
    await openDetail(result.document)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '新版上传或索引失败；请在文档列表查看草稿状态')
    await loadDocuments()
  } finally {
    revisionUploading.value = false
  }
}

async function handlePublish(row: DocumentItem) {
  try {
    await ElMessageBox.confirm(
      `确认已核对《${row.title}》新版的分块、页码和检索结果？发布后旧版将退出学生问答。`,
      '发布新版',
      { type: 'warning', confirmButtonText: '确认发布', cancelButtonText: '继续核对' },
    )
  } catch {
    return
  }
  try {
    const result = await docApi.publishRevision(row.id, '管理端人工核验后发布')
    if (result.warning) ElMessage.warning(result.warning)
    else ElMessage.success('新版已生效，旧版已被替代')
    await Promise.all([loadDocuments(), loadSidePanels()])
    if (detailVisible.value) await openDetail(result.document)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '发布失败，旧版保持原状态')
  }
}

function openMetadata(row: DocumentItem) {
  metadataTarget.value = row
  Object.assign(metadataForm, {
    title: row.title,
    category: row.category,
    department: row.department ?? '',
    doc_number: row.doc_number ?? '',
    source_url: row.source_url ?? '',
    summary: row.summary ?? '',
    published_at: row.published_at ?? '',
    effective_from: row.effective_from ?? '',
    effective_to: row.effective_to ?? '',
  })
  metadataVisible.value = true
}

async function saveMetadata() {
  if (!metadataTarget.value || !metadataForm.title.trim()) {
    ElMessage.warning('标题不能为空')
    return
  }
  metadataSaving.value = true
  try {
    await docApi.updateDocument(metadataTarget.value.id, {
      title: metadataForm.title.trim(), category: metadataForm.category,
      department: metadataForm.department.trim() || null,
      doc_number: metadataForm.doc_number.trim() || null,
      source_url: metadataForm.source_url.trim() || null,
      summary: metadataForm.summary.trim() || null,
      published_at: metadataForm.published_at || null,
      effective_from: metadataForm.effective_from || null,
      effective_to: metadataForm.effective_to || null,
    })
    metadataVisible.value = false
    ElMessage.success('资料信息已更新')
    await loadDocuments()
    if (detailVisible.value) await openDetail(metadataTarget.value)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '资料信息更新失败')
  } finally {
    metadataSaving.value = false
  }
}

// ------------------------------ 详情与操作 ------------------------------

async function openDetail(row: DocumentItem) {
  detailVisible.value = true
  detailLoading.value = true
  activeDetailTab.value = 'chunks'
  chunkPage.value = 1
  try {
    detail.value = await docApi.fetchDocumentDetail(row.id)
    versions.value = await docApi.fetchVersions(row.id)
    await loadChunks(row.id)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '加载详情失败')
  } finally {
    detailLoading.value = false
  }
}

async function loadChunks(documentId: number) {
  const result = await docApi.fetchChunks(documentId, chunkPage.value, 10)
  chunks.value = result.items
  chunkTotal.value = result.meta.total
}

async function handleReindex(row: DocumentItem) {
  await ElMessageBox.confirm(
    `将对《${row.title}》重新解析、分块并生成向量，旧向量会被覆盖。是否继续？`,
    '重新索引',
    { type: 'warning', confirmButtonText: '开始索引', cancelButtonText: '取消' },
  )
  try {
    const outcome = await docApi.reindexDocument(row.id)
    ElMessage.success(
      `索引完成：${outcome.chunk_count} 个分块、${outcome.vector_count} 条向量，耗时 ${outcome.elapsed_ms} ms`,
    )
    await Promise.all([loadDocuments(), loadSidePanels()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '索引失败')
  }
}

async function handleStatusChange(row: DocumentItem, status: string) {
  const label = EFFECTIVE_OPTIONS.find((item) => item.code === status)?.label ?? status
  await ElMessageBox.confirm(
    `将《${row.title}》的生效状态改为「${label}」。停用或过期后该资料不再参与回答。`,
    '修改生效状态',
    { type: 'warning' },
  )
  try {
    await docApi.updateDocumentStatus(row.id, status, '管理端调整')
    ElMessage.success('生效状态已更新')
    await Promise.all([loadDocuments(), loadSidePanels()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '修改失败')
  }
}

async function handleDelete(row: DocumentItem) {
  await ElMessageBox.confirm(
    `删除《${row.title}》将同时删除其全部分块与 Milvus 向量，且不可恢复。是否继续？`,
    '删除文档',
    { type: 'error', confirmButtonText: '确认删除', cancelButtonText: '取消' },
  )
  try {
    const result = await docApi.deleteDocument(row.id, '管理端删除')
    ElMessage.success(
      `已删除：向量 ${result.removed_vectors} 条、分块 ${result.removed_chunks} 条`,
    )
    await Promise.all([loadDocuments(), loadSidePanels()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '删除失败')
  }
}

// ------------------------------ 检索预览 ------------------------------

async function runPreview() {
  if (!previewQuery.value.trim()) {
    ElMessage.warning('请输入要检索的问题或关键词')
    return
  }
  previewLoading.value = true
  try {
    previewResult.value = await docApi.retrievalPreview({
      query: previewQuery.value.trim(),
      document_id: previewTarget.value?.id,
      include_inactive: Boolean(previewTarget.value),
      final_top_k: 5,
    })
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '检索失败')
    previewResult.value = null
  } finally {
    previewLoading.value = false
  }
}

// ------------------------------ 展示辅助 ------------------------------

function categoryLabel(code: string): string {
  return CATEGORY_OPTIONS.find((item) => item.code === code)?.label ?? code
}

function statusTagType(status: string): 'success' | 'info' | 'warning' | 'danger' {
  if (status === 'effective') return 'success'
  if (status === 'draft') return 'info'
  if (status === 'failed') return 'danger'
  return 'warning'
}

function statusLabel(status: string): string {
  return (
    EFFECTIVE_OPTIONS.find((item) => item.code === status)?.label ??
    INDEX_OPTIONS.find((item) => item.code === status)?.label ??
    status
  )
}

function formatSize(bytes: number): string {
  if (!bytes) return '-'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

function formatTime(value: string | null): string {
  return value ? value.replace('T', ' ').slice(0, 19) : '-'
}

const hasFailedIndex = computed(() => items.value.some((item) => item.index_status === 'failed'))

onMounted(async () => {
  await Promise.all([loadDocuments(), loadSidePanels()])
  // 轮询索引中的文档，展示索引进度
  pollTimer = window.setInterval(() => {
    const indexing = items.value.some(
      (item) => item.index_status !== 'indexed' && item.index_status !== 'failed' && item.index_status !== 'pending',
    )
    if (indexing) {
      void loadDocuments()
    }
  }, 5000)
})

onUnmounted(() => {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
})
</script>

<template>
  <div class="docs">
    <!-- 概览：知识库规模与向量库状态 -->
    <section v-if="statistics" class="docs__stats">
      <div class="stat">
        <span class="stat__label">知识文档</span>
        <strong class="stat__value">{{ statistics.documents }}</strong>
      </div>
      <div class="stat">
        <span class="stat__label">生效中</span>
        <strong class="stat__value">{{ statistics.effective_documents }}</strong>
      </div>
      <div class="stat">
        <span class="stat__label">已索引</span>
        <strong class="stat__value">{{ statistics.indexed_documents }}</strong>
      </div>
      <div class="stat">
        <span class="stat__label">知识分块</span>
        <strong class="stat__value">{{ statistics.chunks }}</strong>
      </div>
      <div class="stat">
        <span class="stat__label">Milvus 向量</span>
        <strong class="stat__value">{{ statistics.vector_row_count }}</strong>
      </div>
      <div class="stat">
        <span class="stat__label">向量化设备</span>
        <strong class="stat__value stat__value--text">
          {{ vectorInfo?.embedding_device || '-' }}
        </strong>
      </div>
    </section>

    <el-alert
      v-if="vectorInfo && !vectorInfo.exists"
      type="warning"
      :closable="false"
      show-icon
      title="向量集合尚未创建"
      description="请先上传并索引至少一份文档，系统会自动创建 Milvus Collection 与 BM25 索引。"
    />

    <el-alert
      v-if="hasFailedIndex"
      type="error"
      :closable="false"
      show-icon
      title="存在索引失败的文档"
      description="请在列表中查看失败原因，修正文件后重新索引。"
    />

    <!-- 查询表单 -->
    <section class="panel">
      <div class="panel__header">
        <h2>校园知识文档</h2>
        <div class="docs__actions">
          <el-button size="small" :loading="loading" @click="loadDocuments">刷新</el-button>
          <el-button size="small" type="primary" @click="openUpload">上传文档</el-button>
        </div>
      </div>

      <div class="panel__body docs__filters">
        <el-input
          v-model="query.keyword"
          placeholder="按标题搜索"
          clearable
          style="width: 220px"
          @keyup.enter="loadDocuments"
        />
        <el-select v-model="query.category" placeholder="业务分类" clearable style="width: 160px">
          <el-option
            v-for="item in CATEGORY_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="query.effective_status"
          placeholder="生效状态"
          clearable
          style="width: 140px"
        >
          <el-option
            v-for="item in EFFECTIVE_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select v-model="query.index_status" placeholder="索引状态" clearable style="width: 140px">
          <el-option
            v-for="item in INDEX_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-button type="primary" @click="query.page = 1; loadDocuments()">查询</el-button>
        <el-button @click="resetQuery">重置</el-button>
      </div>

      <el-alert
        v-if="errorText"
        type="error"
        :closable="false"
        show-icon
        :title="errorText"
        class="docs__error"
      />

      <el-table
        v-loading="loading"
        :data="items"
        border
        stripe
        size="default"
        empty-text="暂无文档，请先上传校园规章、办事指南或通知公告"
      >
        <el-table-column prop="id" label="ID" width="70" />
        <el-table-column label="标题" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">
            <a href="javascript:void(0)" @click="openDetail(row)">{{ row.title }}</a>
          </template>
        </el-table-column>
        <el-table-column label="分类" width="130">
          <template #default="{ row }">{{ categoryLabel(row.category) }}</template>
        </el-table-column>
        <el-table-column prop="department" label="归口部门" width="120">
          <template #default="{ row }">{{ row.department || '-' }}</template>
        </el-table-column>
        <el-table-column prop="current_version" label="版本" width="90" />
        <el-table-column label="生效状态" width="110">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.effective_status)" effect="plain" size="small">
              {{ statusLabel(row.effective_status) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="索引状态" width="150">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.index_status)" effect="plain" size="small">
              {{ statusLabel(row.index_status) }}
            </el-tag>
            <el-tooltip v-if="row.index_error" :content="row.index_error" placement="top">
              <span class="docs__error-hint">原因</span>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="分块" width="80">
          <template #default="{ row }">{{ row.chunk_count }}</template>
        </el-table-column>
        <el-table-column label="大小" width="100">
          <template #default="{ row }">{{ formatSize(row.file_size) }}</template>
        </el-table-column>
        <el-table-column label="上传时间" width="160">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="370" fixed="right">
          <template #default="{ row }">
            <el-button size="small" text @click="openDetail(row)">详情</el-button>
            <el-button size="small" text @click="openMetadata(row)">编辑</el-button>
            <el-button
              v-if="row.effective_status === 'effective' && row.index_status === 'indexed'"
              size="small" text @click="openRevision(row)"
            >上传新版</el-button>
            <el-button
              v-if="row.supersedes_document_id && row.effective_status === 'draft' && row.index_status === 'indexed'"
              size="small" text type="primary" @click="handlePublish(row)"
            >发布新版</el-button>
            <el-button size="small" text @click="handleReindex(row)">重新索引</el-button>
            <el-dropdown
              trigger="click"
              @command="(command: string) => handleStatusChange(row, command)"
            >
              <el-button size="small" text>状态</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item
                    v-for="item in EFFECTIVE_OPTIONS"
                    :key="item.code"
                    :command="item.code"
                    :disabled="item.code === row.effective_status || (item.code === 'effective' && Boolean(row.supersedes_document_id))"
                  >
                    {{ item.label }}
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
            <el-button size="small" text type="danger" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="docs__pagination">
        <el-pagination
          v-model:current-page="query.page"
          v-model:page-size="query.page_size"
          :total="total"
          :page-sizes="[10, 20, 50]"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="loadDocuments"
          @size-change="query.page = 1; loadDocuments()"
        />
      </div>
    </section>

    <div class="docs__grid">
      <!-- 向量库结构自检：对应 Milvus 字段与 BM25 配置要求 -->
      <section class="panel">
        <div class="panel__header">
          <h2>向量库配置</h2>
          <span class="text-small text-secondary">Milvus Collection 结构自检</span>
        </div>
        <div class="panel__body" v-loading="!vectorInfo">
          <el-descriptions v-if="vectorInfo" :column="2" border size="small">
            <el-descriptions-item label="集合名">
              <span class="mono">{{ vectorInfo.collection }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="向量条数">{{ vectorInfo.row_count }}</el-descriptions-item>
            <el-descriptions-item label="稠密向量维度">
              {{ vectorInfo.dimension }}
            </el-descriptions-item>
            <el-descriptions-item label="向量化模型">
              {{ vectorInfo.embedding_model }}（{{ vectorInfo.embedding_device }}）
            </el-descriptions-item>
            <el-descriptions-item label="BM25 函数" :span="2">
              <span v-if="vectorInfo.functions.length" class="mono">
                {{ vectorInfo.functions[0].input_field_names?.join(',') }} →
                {{ vectorInfo.functions[0].output_field_names?.join(',') }}
              </span>
              <span v-else class="text-secondary">尚未创建</span>
            </el-descriptions-item>
            <el-descriptions-item label="字段" :span="2">
              <div class="docs__fields">
                <el-tag
                  v-for="field in vectorInfo.fields"
                  :key="field.name"
                  size="small"
                  effect="plain"
                  class="docs__field-tag"
                >
                  {{ field.name }}
                </el-tag>
              </div>
            </el-descriptions-item>
            <el-descriptions-item label="索引类型" :span="2">
              <div class="docs__fields">
                <el-tag
                  v-for="(value, key) in vectorInfo.index_types"
                  :key="key"
                  size="small"
                  type="info"
                  effect="plain"
                  class="docs__field-tag"
                >
                  {{ key }}: {{ value }}
                </el-tag>
              </div>
            </el-descriptions-item>
          </el-descriptions>
          <el-empty v-else description="Milvus 不可用或集合未创建" :image-size="70" />
        </div>
      </section>

      <!-- 索引任务进度 -->
      <section class="panel">
        <div class="panel__header">
          <h2>最近索引任务</h2>
          <el-button size="small" text @click="loadSidePanels">刷新</el-button>
        </div>
        <div class="panel__body">
          <el-table :data="tasks" size="small" border empty-text="暂无索引任务">
            <el-table-column prop="document_id" label="文档" width="70" />
            <el-table-column label="类型" width="90">
              <template #default="{ row }">
                {{ row.task_type === 'reindex' ? '重新索引' : '首次索引' }}
              </template>
            </el-table-column>
            <el-table-column label="进度" min-width="140">
              <template #default="{ row }">
                <el-progress
                  :percentage="row.progress"
                  :status="row.status === 'failed' ? 'exception' : row.status === 'succeeded' ? 'success' : undefined"
                  :stroke-width="12"
                />
              </template>
            </el-table-column>
            <el-table-column label="阶段" width="100">
              <template #default="{ row }">{{ row.stage || '-' }}</template>
            </el-table-column>
            <el-table-column label="分块" width="80">
              <template #default="{ row }">{{ row.done_chunks }}/{{ row.total_chunks }}</template>
            </el-table-column>
          </el-table>
        </div>
      </section>
    </div>

    <!-- 检索预览：验证「已入库即可检索」 -->
    <section class="panel">
      <div class="panel__header">
        <h2>检索预览</h2>
        <span class="text-small text-secondary">元数据过滤 → BGE-M3 稠密检索 → Milvus BM25 → RRF 融合</span>
      </div>
      <div class="panel__body">
        <el-alert
          v-if="previewTarget"
          type="info" :closable="false"
          :title="`正在核验《${previewTarget.title}》（ID ${previewTarget.id}，草稿亦可预览）`"
        >
          <template #default><el-button size="small" text @click="previewTarget = null">清除文档筛选</el-button></template>
        </el-alert>
        <div class="docs__preview-input">
          <el-input
            v-model="previewQuery"
            placeholder="输入一个学生可能提出的问题，例如：重修报名需要哪些材料"
            clearable
            @keyup.enter="runPreview"
          />
          <el-button type="primary" :loading="previewLoading" @click="runPreview">检索</el-button>
        </div>

        <template v-if="previewResult">
          <div class="meta-line docs__preview-meta">
            <span>过滤条件：<span class="mono">{{ previewResult.filter_expr || '（无）' }}</span></span>
            <span>稠密命中 {{ previewResult.dense_hits.length }}</span>
            <span>BM25 命中 {{ previewResult.sparse_hits.length }}</span>
            <span>融合后 {{ previewResult.fused_hits.length }}</span>
            <span>耗时 {{ previewResult.elapsed_ms }} ms</span>
          </div>

          <el-table :data="previewResult.fused_hits" size="small" border>
            <el-table-column prop="rank" label="#" width="50" />
            <el-table-column label="来源" min-width="200">
              <template #default="{ row }">
                <div>{{ row.title }}</div>
                <div class="text-small text-secondary">
                  {{ row.department || '-' }}
                  <template v-if="row.page_number"> · 第 {{ row.page_number }} 页</template>
                  <template v-if="row.heading"> · {{ row.heading }}</template>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="命中通道" width="100">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ row.channel }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="score" label="RRF 得分" width="110" />
            <el-table-column label="内容片段" min-width="320" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="text-small">{{ row.content.slice(0, 120) }}</span>
              </template>
            </el-table-column>
          </el-table>

          <el-empty
            v-if="!previewResult.fused_hits.length"
            description="未召回到任何片段，请确认文档已索引且状态为生效中"
            :image-size="70"
          />
        </template>
      </div>
    </section>

    <!-- 上传对话框 -->
    <el-dialog v-model="uploadDialogVisible" title="上传校园知识文档" width="720px">
      <el-form ref="formRef" :model="uploadForm" :rules="uploadRules" label-width="110px">
        <el-form-item label="选择文件" required>
          <el-upload
            :auto-upload="false"
            :limit="1"
            :show-file-list="true"
            accept=".pdf,.docx,.txt,.md,.html,.htm"
            :on-change="handleFileChange"
          >
            <el-button>选择文件</el-button>
            <template #tip>
              <div class="text-small text-secondary">
                支持 PDF / DOCX / TXT / Markdown，单文件不超过 50 MB。
                系统会校验扩展名、MIME、内容签名与文件名，并清洗页眉页脚后分块入库。
              </div>
            </template>
          </el-upload>
        </el-form-item>

        <el-form-item label="标题">
          <el-input v-model="uploadForm.title" placeholder="留空则使用文件名" maxlength="255" />
        </el-form-item>

        <el-form-item label="业务分类" prop="category">
          <el-select v-model="uploadForm.category" style="width: 100%">
            <el-option
              v-for="item in CATEGORY_OPTIONS"
              :key="item.code"
              :label="item.label"
              :value="item.code"
            />
          </el-select>
        </el-form-item>

        <el-form-item label="归口部门">
          <el-input v-model="uploadForm.department" placeholder="如：教务处" maxlength="64" />
        </el-form-item>

        <el-form-item label="版本与状态">
          <div class="docs__inline">
            <el-input v-model="uploadForm.version" placeholder="版本号" style="width: 140px" />
            <el-tag type="info" effect="plain">草稿 · 索引核验后再发布</el-tag>
            <el-date-picker
              v-model="uploadForm.published_at"
              type="date"
              placeholder="发布日期"
              value-format="YYYY-MM-DD"
              style="width: 160px"
            />
          </div>
        </el-form-item>

        <el-form-item label="文号">
          <el-input v-model="uploadForm.doc_number" placeholder="如：校教字〔2025〕12 号" />
        </el-form-item>

        <el-form-item label="原文链接">
          <el-input v-model="uploadForm.source_url" placeholder="https://" maxlength="512" />
        </el-form-item>

        <el-form-item label="摘要">
          <el-input v-model="uploadForm.summary" type="textarea" :rows="2" maxlength="512" />
        </el-form-item>

        <el-form-item label="处理选项">
          <div class="docs__inline-column">
            <el-checkbox v-model="uploadForm.auto_index">
              上传后立即建立向量索引
            </el-checkbox>
            <el-checkbox v-model="uploadForm.allow_duplicate">
              允许重复文件（默认按内容指纹去重）
            </el-checkbox>
          </div>
        </el-form-item>

        <el-form-item v-if="uploading" label="上传进度">
          <el-progress :percentage="uploadPercent" style="width: 100%" />
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="uploadDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="uploading" @click="submitUpload">
          {{ uploadForm.auto_index ? '上传并索引' : '仅上传' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="revisionVisible" title="上传政策新版" width="620px" :close-on-click-modal="!revisionUploading">
      <p>替代《{{ revisionSource?.title }}》。旧版会保持生效，直到新版索引完成并由管理员确认发布。</p>
      <el-form label-width="100px">
        <el-form-item label="新版文件" required>
          <el-upload v-if="revisionVisible" :auto-upload="false" :limit="1" accept=".pdf,.docx,.txt,.md,.html,.htm"
            :on-change="handleRevisionFileChange"
            :on-remove="() => revisionFile = null">
            <el-button>选择文件</el-button>
          </el-upload>
        </el-form-item>
        <el-form-item label="版本号" required><el-input v-model="revisionForm.version" placeholder="例如 v2026.2" maxlength="32" /></el-form-item>
        <el-form-item label="发布日期"><el-date-picker v-model="revisionForm.published_at" type="date" value-format="YYYY-MM-DD" /></el-form-item>
        <el-form-item label="修订说明" required><el-input v-model="revisionForm.changelog" type="textarea" :rows="3" maxlength="512" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="revisionUploading" @click="revisionVisible = false">取消</el-button>
        <el-button type="primary" :loading="revisionUploading" @click="submitRevision">上传并索引为草稿</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="metadataVisible" title="编辑政策资料信息" width="620px">
      <el-form label-width="100px">
        <el-form-item label="标题" required><el-input v-model="metadataForm.title" maxlength="255" /></el-form-item>
        <el-form-item label="业务分类">
          <el-select v-model="metadataForm.category" style="width: 100%">
            <el-option v-for="item in CATEGORY_OPTIONS" :key="item.code" :label="item.label" :value="item.code" />
          </el-select>
        </el-form-item>
        <el-form-item label="归口部门"><el-input v-model="metadataForm.department" maxlength="64" /></el-form-item>
        <el-form-item label="文号"><el-input v-model="metadataForm.doc_number" maxlength="64" /></el-form-item>
        <el-form-item label="发布日期"><el-date-picker v-model="metadataForm.published_at" type="date" value-format="YYYY-MM-DD" /></el-form-item>
        <el-form-item label="生效日期"><el-date-picker v-model="metadataForm.effective_from" type="date" value-format="YYYY-MM-DD" /></el-form-item>
        <el-form-item label="失效日期"><el-date-picker v-model="metadataForm.effective_to" type="date" value-format="YYYY-MM-DD" /></el-form-item>
        <el-form-item label="原文链接"><el-input v-model="metadataForm.source_url" maxlength="512" /></el-form-item>
        <el-form-item label="摘要"><el-input v-model="metadataForm.summary" type="textarea" maxlength="512" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="metadataVisible = false">取消</el-button>
        <el-button type="primary" :loading="metadataSaving" @click="saveMetadata">保存</el-button>
      </template>
    </el-dialog>

    <!-- 上传结果摘要 -->
    <el-dialog v-model="lastOutcomeDialog" title="索引结果" width="620px">
      <template v-if="lastOutcome">
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="文档">{{ lastOutcome.title }}</el-descriptions-item>
          <el-descriptions-item label="耗时">{{ lastOutcome.elapsed_ms }} ms</el-descriptions-item>
          <el-descriptions-item label="页数">{{ lastOutcome.page_count }}</el-descriptions-item>
          <el-descriptions-item label="分块数">{{ lastOutcome.chunk_count }}</el-descriptions-item>
          <el-descriptions-item label="向量数">{{ lastOutcome.vector_count }}</el-descriptions-item>
        </el-descriptions>

        <div v-if="lastOutcome.headings.length" class="docs__outcome-block">
          <div class="section-title">识别到的章节</div>
          <div class="docs__fields">
            <el-tag
              v-for="heading in lastOutcome.headings"
              :key="heading"
              size="small"
              effect="plain"
              class="docs__field-tag"
            >
              {{ heading }}
            </el-tag>
          </div>
        </div>

        <el-alert
          v-for="warning in lastOutcome.warnings"
          :key="warning"
          type="warning"
          :closable="false"
          show-icon
          :title="warning"
          class="docs__outcome-block"
        />
      </template>
    </el-dialog>

    <!-- 详情抽屉 -->
    <el-drawer v-model="detailVisible" title="文档详情" size="720px">
      <div v-loading="detailLoading">
        <el-descriptions v-if="detail" :column="2" border size="small">
          <el-descriptions-item label="标题" :span="2">{{ detail.title }}</el-descriptions-item>
          <el-descriptions-item label="分类">{{ categoryLabel(detail.category) }}</el-descriptions-item>
          <el-descriptions-item label="归口部门">{{ detail.department || '-' }}</el-descriptions-item>
          <el-descriptions-item label="版本">{{ detail.current_version }}</el-descriptions-item>
          <el-descriptions-item v-if="detail.supersedes_document_id" label="替代文档">
            #{{ detail.supersedes_document_id }}（发布前旧版仍可回答）
          </el-descriptions-item>
          <el-descriptions-item label="生效状态">
            {{ statusLabel(detail.effective_status) }}
          </el-descriptions-item>
          <el-descriptions-item label="发布/生效">
            {{ detail.published_at || '-' }} / {{ detail.effective_from || '-' }}
          </el-descriptions-item>
          <el-descriptions-item label="文号">{{ detail.doc_number || '-' }}</el-descriptions-item>
          <el-descriptions-item label="文件名" :span="2">
            {{ detail.file_name }}（{{ formatSize(detail.file_size) }}）
          </el-descriptions-item>
          <el-descriptions-item label="页数/字符数">
            {{ detail.page_count }} / {{ detail.char_count }}
          </el-descriptions-item>
          <el-descriptions-item label="分块数">{{ detail.chunk_count }}</el-descriptions-item>
          <el-descriptions-item label="内容指纹" :span="2">
            <span class="mono text-small">{{ detail.content_hash }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="原文链接" :span="2">
            <a v-if="detail.source_url" :href="detail.source_url" target="_blank" rel="noreferrer">
              {{ detail.source_url }}
            </a>
            <span v-else>-</span>
          </el-descriptions-item>
          <el-descriptions-item v-if="detail.index_error" label="索引失败原因" :span="2">
            <span class="text-small">{{ detail.index_error }}</span>
          </el-descriptions-item>
        </el-descriptions>

        <div v-if="detail" class="docs__actions">
          <el-button size="small" @click="previewTarget = detail; previewResult = null; ElMessage.info('已选择此文档，请在下方检索预览中输入测试问题')">
            核验该文档检索
          </el-button>
          <el-button v-if="detail.supersedes_document_id && detail.effective_status === 'draft' && detail.index_status === 'indexed'"
            type="primary" size="small" @click="handlePublish(detail)">发布并替代旧版</el-button>
        </div>

        <el-tabs v-model="activeDetailTab" class="docs__detail-tabs">
          <el-tab-pane label="知识分块" name="chunks">
            <el-table :data="chunks" size="small" border>
              <el-table-column prop="chunk_index" label="#" width="55" />
              <el-table-column label="章节" width="130" show-overflow-tooltip>
                <template #default="{ row }">{{ row.heading || '-' }}</template>
              </el-table-column>
              <el-table-column label="页码" width="70">
                <template #default="{ row }">{{ row.page_number ?? '-' }}</template>
              </el-table-column>
              <el-table-column label="向量主键" width="90">
                <template #default="{ row }">
                  <span class="mono text-small">{{ row.vector_id || '-' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="内容" min-width="320">
                <template #default="{ row }">
                  <div class="text-small">{{ row.content }}</div>
                </template>
              </el-table-column>
            </el-table>
            <div class="docs__pagination">
              <el-pagination
                v-model:current-page="chunkPage"
                :page-size="10"
                :total="chunkTotal"
                layout="total, prev, pager, next"
                @current-change="detail && loadChunks(detail.id)"
              />
            </div>
          </el-tab-pane>

          <el-tab-pane label="版本记录" name="versions">
            <el-table :data="versions" size="small" border>
              <el-table-column prop="version" label="版本" width="100" />
              <el-table-column prop="effective_status" label="状态" width="110">
                <template #default="{ row }">{{ statusLabel(row.effective_status) }}</template>
              </el-table-column>
              <el-table-column label="当前" width="70">
                <template #default="{ row }">
                  <el-tag v-if="row.is_current" size="small" type="success" effect="plain">是</el-tag>
                  <span v-else>-</span>
                </template>
              </el-table-column>
              <el-table-column prop="changelog" label="修订说明" min-width="160" show-overflow-tooltip />
              <el-table-column label="时间" width="160">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
        </el-tabs>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped lang="scss">
.docs {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.docs__stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--space-md);
}

.stat {
  padding: var(--space-md);
  background: var(--c-bg-panel);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
}

.stat__label {
  display: block;
  font-size: 12.5px;
  color: var(--c-text-secondary);
}

.stat__value {
  font-size: 20px;
  color: var(--c-primary);

  &--text {
    font-size: 15px;
  }
}

.docs__actions {
  display: flex;
  gap: var(--space-sm);
}

.docs__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding-bottom: var(--space-sm);
}

.docs__error {
  margin: 0 var(--space-lg) var(--space-sm);
}

.docs__pagination {
  display: flex;
  justify-content: flex-end;
  padding: var(--space-md) var(--space-lg) 0;
}

.docs__grid {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  gap: var(--space-lg);
}

.docs__fields {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.docs__field-tag {
  font-family: Consolas, 'Courier New', monospace;
}

.docs__error-hint {
  margin-left: 6px;
  font-size: 12px;
  color: var(--c-danger);
  cursor: help;
  text-decoration: underline dotted;
}

.docs__preview-input {
  display: flex;
  gap: var(--space-sm);
  margin-bottom: var(--space-md);
}

.docs__preview-meta {
  margin-bottom: var(--space-sm);
}

.docs__inline {
  display: flex;
  gap: var(--space-sm);
}

.docs__inline-column {
  display: flex;
  flex-direction: column;
}

.docs__outcome-block {
  margin-top: var(--space-md);
}

.docs__detail-tabs {
  margin-top: var(--space-lg);
}

@media (max-width: 1180px) {
  .docs__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
