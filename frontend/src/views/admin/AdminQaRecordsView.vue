<script setup lang="ts">
/**
 * 管理端 · 问答记录
 *
 * 用于管理员追溯每一次问答：按条件筛选记录，查看回答全文、引用来源、
 * 节点执行记录、核验结论、路由决策与用户反馈。
 *
 * 隐私约定：本页只展示对外可见的回答内容与过程元数据，
 * **不展示模型的隐藏推理内容**（系统本身也不保存推理过程）。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'

import { fetchQaRecordDetail, fetchQaRecords } from '@/api/adminConsole'
import type { QaRecordDetail, QaRecordItem, QaRecordQuery } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import StatusTag from '@/components/StatusTag.vue'
import { AFFAIRS_CATEGORIES } from '@/config/affairs'

// ------------------------------ 字典 ------------------------------

/** 领域选项：以校园事务分类配置为准 */
const CATEGORY_OPTIONS: { code: string; label: string }[] = AFFAIRS_CATEGORIES.map((item) => ({
  code: item.key,
  label: item.title,
}))

// 通知与办事指南（notice）属于后端可选领域，配置中缺失时补齐
if (!CATEGORY_OPTIONS.some((item) => item.code === 'notice')) {
  CATEGORY_OPTIONS.push({ code: 'notice', label: '通知与办事指南' })
}

const RISK_OPTIONS = [
  { code: 'low', label: '低风险' },
  { code: 'medium', label: '中风险' },
  { code: 'high', label: '高风险' },
]

const ANSWER_OPTIONS = [
  { code: 'answered', label: '已回答' },
  { code: 'refused', label: '证据不足拒答' },
  { code: 'failed', label: '生成失败' },
]

const EVIDENCE_OPTIONS = [
  { code: 'sufficient', label: '证据充分' },
  { code: 'partial', label: '证据部分' },
  { code: 'insufficient', label: '证据不足' },
]

/** 布尔筛选（跨领域 / 是否有反馈）：'' 表示不限 */
const BOOL_OPTIONS = [
  { code: 'true', label: '是' },
  { code: 'false', label: '否' },
]

/** 节点执行状态（与后端 AgentRunStatus 一致） */
const RUN_STATUS_LABEL: Record<string, string> = {
  succeeded: '完成',
  degraded: '降级',
  skipped: '跳过',
  failed: '失败',
}

const RUN_STATUS_TAG: Record<string, 'success' | 'warning' | 'info' | 'danger'> = {
  succeeded: 'success',
  degraded: 'warning',
  skipped: 'info',
  failed: 'danger',
}

/** 路由来源 */
const ROUTE_SOURCE_LABEL: Record<string, string> = {
  rule: '规则路由',
  llm: '模型路由',
  fallback: '兜底路由',
}

const COMPLEXITY_LABEL: Record<string, string> = {
  simple: '简单（单智能体）',
  complex: '复杂（多智能体协同）',
}

/** 用户反馈原因分类（与后端 FeedbackReason 一致） */
const REASON_LABEL: Record<string, string> = {
  expired: '资料过期',
  off_topic: '答非所问',
  untrustworthy: '来源不可信',
  incomplete: '信息不全',
  other: '其他',
}

// ------------------------------ 列表状态 ------------------------------

interface QaFilters {
  keyword: string
  category: string
  risk_level: string
  answer_status: string
  evidence_status: string
  is_cross_domain: string
  has_feedback: string
  /** [开始时间, 结束时间]，未选择时为 undefined */
  date_range: string[] | undefined
}

function createFilters(): QaFilters {
  return {
    keyword: '',
    category: '',
    risk_level: '',
    answer_status: '',
    evidence_status: '',
    is_cross_domain: '',
    has_feedback: '',
    date_range: undefined,
  }
}

const filters = reactive<QaFilters>(createFilters())
const items = ref<QaRecordItem[]>([])
const loading = ref(false)
const errorText = ref('')
const page = ref(1)
const pageSize = ref(10)
const total = ref(0)

/** 重置筛选时抑制 watch 触发的重复请求 */
let skipFilterWatch = false

async function loadRecords() {
  loading.value = true
  errorText.value = ''
  try {
    const params: QaRecordQuery = { page: page.value, page_size: pageSize.value }
    const keyword = filters.keyword.trim()
    if (keyword) params.keyword = keyword
    if (filters.category) params.category = filters.category
    if (filters.risk_level) params.risk_level = filters.risk_level
    if (filters.answer_status) params.answer_status = filters.answer_status
    if (filters.evidence_status) params.evidence_status = filters.evidence_status
    if (filters.is_cross_domain) params.is_cross_domain = filters.is_cross_domain === 'true'
    if (filters.has_feedback) params.has_feedback = filters.has_feedback === 'true'
    if (Array.isArray(filters.date_range) && filters.date_range.length === 2) {
      params.date_from = filters.date_range[0]
      params.date_to = filters.date_range[1]
    }

    const result = await fetchQaRecords(params)
    items.value = result.items
    total.value = result.meta.total
  } catch (error) {
    errorText.value = error instanceof ApiError ? error.message : '加载失败'
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

/** 回到第一页重新查询（筛选条件变化与「查询」按钮共用） */
function search() {
  page.value = 1
  void loadRecords()
}

function resetFilters() {
  skipFilterWatch = true
  Object.assign(filters, createFilters())
  page.value = 1
  void loadRecords()
  void nextTick(() => {
    skipFilterWatch = false
  })
}

function handlePageChange(value: number) {
  page.value = value
  void loadRecords()
}

function handlePageSizeChange(value: number) {
  pageSize.value = value
  page.value = 1
  void loadRecords()
}

// 下拉与时间条件变化后即时查询；关键词输入框仍由回车或「查询」按钮触发
watch(
  () => [
    filters.category,
    filters.risk_level,
    filters.answer_status,
    filters.evidence_status,
    filters.is_cross_domain,
    filters.has_feedback,
    filters.date_range,
  ],
  () => {
    if (skipFilterWatch) return
    search()
  },
)

// ------------------------------ 详情抽屉 ------------------------------

const detailVisible = ref(false)
const detailLoading = ref(false)
const detailError = ref('')
const detail = ref<QaRecordDetail | null>(null)
const detailId = ref<number | null>(null)

/** 抽屉宽度：常规屏幕 60%，窄屏占满，避免表格被压缩 */
const drawerSize = ref('60%')

function syncDrawerSize() {
  drawerSize.value = window.innerWidth <= 900 ? '100%' : '60%'
}

async function loadDetail() {
  if (detailId.value === null) return
  detailLoading.value = true
  detailError.value = ''
  try {
    detail.value = await fetchQaRecordDetail(detailId.value)
  } catch (error) {
    detailError.value = error instanceof ApiError ? error.message : '加载详情失败'
    detail.value = null
  } finally {
    detailLoading.value = false
  }
}

function openDetail(row: QaRecordItem) {
  detailId.value = row.id
  detail.value = null
  detailError.value = ''
  detailVisible.value = true
  void loadDetail()
}

// ------------------------------ 详情派生数据 ------------------------------

function readText(source: Record<string, unknown>, key: string): string {
  const value = source[key]
  return typeof value === 'string' ? value : ''
}

function readNumber(source: Record<string, unknown>, key: string): number | null {
  const value = source[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function readFlag(source: Record<string, unknown>, key: string): boolean | null {
  const value = source[key]
  return typeof value === 'boolean' ? value : null
}

function readTextList(source: Record<string, unknown>, key: string): string[] {
  const value = source[key]
  if (!Array.isArray(value)) return []
  return value.filter((item): item is string => typeof item === 'string')
}

/** 主控下发给各智能体的子任务 */
function readPlans(source: Record<string, unknown>): { agent: string; subQuestion: string }[] {
  const value = source['plans']
  if (!Array.isArray(value)) return []
  const plans: { agent: string; subQuestion: string }[] = []
  for (const item of value) {
    if (typeof item !== 'object' || item === null) continue
    const record = item as Record<string, unknown>
    plans.push({
      agent: readText(record, 'agent'),
      subQuestion: readText(record, 'sub_question'),
    })
  }
  return plans
}

/**
 * 路由决策逐字段读取，便于按行展示；
 * 对象结构由后端 RouteDecisionOut 固定，不做整段 JSON 展示。
 */
const routeView = computed(() => {
  const raw = detail.value?.route_decision
  if (!raw) return null
  return {
    source: readText(raw, 'source'),
    agents: readTextList(raw, 'agents'),
    domains: readTextList(raw, 'domains'),
    primaryDomain: readText(raw, 'primary_domain'),
    complexity: readText(raw, 'complexity'),
    riskLevel: readText(raw, 'risk_level'),
    isCrossDomain: readFlag(raw, 'is_cross_domain'),
    fallbackUsed: readFlag(raw, 'fallback_used'),
    confidence: readNumber(raw, 'confidence'),
    elapsedMs: readNumber(raw, 'elapsed_ms'),
    reason: readText(raw, 'reason'),
    plans: readPlans(raw),
  }
})

/** 核验说明：后端保存为字符串列表，历史数据可能是对象，这里做兼容读取 */
function noteText(note: unknown): string {
  if (typeof note === 'string') return note
  if (typeof note === 'object' && note !== null) {
    const record = note as Record<string, unknown>
    for (const key of ['message', 'check_label', 'check']) {
      const value = record[key]
      if (typeof value === 'string' && value) return value
    }
  }
  return ''
}

const verifyNotes = computed<string[]>(() =>
  (detail.value?.verify_notes ?? [])
    .map(noteText)
    .filter((text) => text.length > 0),
)

// ------------------------------ 展示辅助 ------------------------------

function categoryLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return CATEGORY_OPTIONS.find((item) => item.code === code)?.label ?? code
}

function reasonLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return REASON_LABEL[code] ?? code
}

/** 字典未命中时回落到后端原始编码，缺失时显示占位符 */
function dictLabel(dict: Record<string, string>, code: string): string {
  if (!code) return '—'
  return dict[code] ?? code
}

function yesNo(value: boolean | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return value ? '是' : '否'
}

/** 核验结论：null 表示因预算限制未执行核验 */
function verifyCode(passed: boolean | null | undefined): string {
  if (passed === null || passed === undefined) return 'unknown'
  return String(passed)
}

/** 毫秒 → ms / s */
function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—'
  if (ms < 1000) return `${ms} ms`
  return `${(ms / 1000).toFixed(1)} s`
}

/** 时间统一格式化为 YYYY-MM-DD HH:mm */
function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

onMounted(() => {
  syncDrawerSize()
  window.addEventListener('resize', syncDrawerSize)
  void loadRecords()
})

onUnmounted(() => {
  window.removeEventListener('resize', syncDrawerSize)
})
</script>

<template>
  <div class="qa-records">
    <PageHeader
      title="问答记录"
      description="追溯每一次校园事务问答：提问、路由决策、引用来源、节点耗时与核验结论。"
      :breadcrumb="[{ label: '管理后台', to: '/admin' }, { label: '问答记录' }]"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="search">刷新</el-button>
      </template>
    </PageHeader>

    <section class="panel">
      <div class="panel__header">
        <h2>记录查询</h2>
        <span class="text-small text-secondary">按记录 ID 倒序，最新提问在前</span>
      </div>

      <div class="panel__body qa-records__filters">
        <el-input
          v-model="filters.keyword"
          placeholder="按问题文本搜索"
          clearable
          style="width: 220px"
          @keyup.enter="search"
        />
        <el-select v-model="filters.category" placeholder="领域分类" clearable style="width: 160px">
          <el-option
            v-for="item in CATEGORY_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select v-model="filters.risk_level" placeholder="风险等级" clearable style="width: 130px">
          <el-option
            v-for="item in RISK_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="filters.answer_status"
          placeholder="回答状态"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="item in ANSWER_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="filters.evidence_status"
          placeholder="证据充分性"
          clearable
          style="width: 140px"
        >
          <el-option
            v-for="item in EVIDENCE_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="filters.is_cross_domain"
          placeholder="是否跨领域"
          clearable
          style="width: 130px"
        >
          <el-option
            v-for="item in BOOL_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="filters.has_feedback"
          placeholder="是否有反馈"
          clearable
          style="width: 130px"
        >
          <el-option
            v-for="item in BOOL_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-date-picker
          v-model="filters.date_range"
          type="datetimerange"
          range-separator="至"
          start-placeholder="开始时间"
          end-placeholder="结束时间"
          value-format="YYYY-MM-DD HH:mm:ss"
          style="width: 360px"
        />
        <el-button type="primary" @click="search">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>

      <div class="qa-records__list">
        <DataState
          :loading="loading"
          :error="errorText"
          :empty="!items.length"
          :skeleton-rows="6"
          empty-title="没有符合条件的问答记录"
          empty-hint="可以放宽时间区间或清空筛选条件后重试；若确实没有记录，说明学生尚未提交问题。"
          @retry="loadRecords"
        >
          <div class="table-scroll">
            <el-table :data="items" border stripe size="default">
              <el-table-column prop="id" label="ID" width="80" align="right" />
              <el-table-column label="提问时间" width="150">
                <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="提问人" width="110">
                <template #default="{ row }">{{ row.user_label || '—' }}</template>
              </el-table-column>
              <el-table-column label="问题" min-width="260" show-overflow-tooltip>
                <template #default="{ row }">
                  <a href="javascript:void(0)" @click="openDetail(row)">{{ row.question }}</a>
                </template>
              </el-table-column>
              <el-table-column label="领域" width="130">
                <template #default="{ row }">{{ categoryLabel(row.category) }}</template>
              </el-table-column>
              <el-table-column label="风险" width="100">
                <template #default="{ row }">
                  <StatusTag kind="risk" :code="row.risk_level" />
                </template>
              </el-table-column>
              <el-table-column label="回答状态" width="120">
                <template #default="{ row }">
                  <StatusTag kind="answer" :code="row.answer_status" />
                </template>
              </el-table-column>
              <el-table-column label="证据" width="110">
                <template #default="{ row }">
                  <StatusTag v-if="row.evidence_status" kind="evidence" :code="row.evidence_status" />
                  <span v-else class="text-secondary">—</span>
                </template>
              </el-table-column>
              <el-table-column label="总耗时" width="100" align="right">
                <template #default="{ row }">{{ formatDuration(row.total_ms) }}</template>
              </el-table-column>
              <el-table-column prop="llm_calls" label="模型调用" width="100" align="right" />
              <el-table-column label="有反馈" width="90">
                <template #default="{ row }">{{ yesNo(row.has_feedback) }}</template>
              </el-table-column>
              <el-table-column label="操作" width="110" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" text @click="openDetail(row)">查看详情</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>

          <PaginationBar
            :page="page"
            :page-size="pageSize"
            :total="total"
            :disabled="loading"
            @update:page="handlePageChange"
            @update:page-size="handlePageSizeChange"
          />
        </DataState>
      </div>
    </section>

    <!-- 详情抽屉：回答全文、引用来源、节点记录、核验与路由决策 -->
    <el-drawer v-model="detailVisible" title="问答记录详情" :size="drawerSize">
      <div class="qa-records__detail">
        <el-alert
          type="info"
          :closable="false"
          show-icon
          title="本页不展示模型隐藏推理内容"
          description="系统只保存对外可见的回答、引用来源与过程元数据（节点耗时、核验结论、路由决策），不含模型的思考过程。"
        />

        <DataState
          :loading="detailLoading"
          :error="detailError"
          :empty="!detail"
          min-height="220px"
          empty-title="没有取到记录详情"
          empty-hint="该记录可能已被清理，请返回列表重新选择。"
          @retry="loadDetail"
        >
          <template v-if="detail">
            <!-- 基本信息 -->
            <div class="section-title qa-records__block">基本信息</div>
            <el-descriptions :column="2" border size="small">
              <el-descriptions-item label="提问人">
                {{ detail.user_label || '—' }}
              </el-descriptions-item>
              <el-descriptions-item label="提问时间">
                {{ formatDateTime(detail.created_at) }}
              </el-descriptions-item>
              <el-descriptions-item label="请求编号" :span="2">
                <span class="mono">{{ detail.request_id || '—' }}</span>
              </el-descriptions-item>
              <el-descriptions-item label="领域">
                {{ categoryLabel(detail.category) }}
              </el-descriptions-item>
              <el-descriptions-item label="风险等级">
                <StatusTag kind="risk" :code="detail.risk_level" />
              </el-descriptions-item>
              <el-descriptions-item label="回答状态">
                <StatusTag kind="answer" :code="detail.answer_status" />
              </el-descriptions-item>
              <el-descriptions-item label="证据充分性">
                <StatusTag
                  v-if="detail.evidence_status"
                  kind="evidence"
                  :code="detail.evidence_status"
                />
                <span v-else>—</span>
              </el-descriptions-item>
              <el-descriptions-item label="是否跨领域">
                {{ yesNo(detail.is_cross_domain) }}
                <span v-if="detail.route_agents.length" class="text-small text-secondary">
                  （{{ detail.route_agents.map((agent) => categoryLabel(agent)).join('、') }}）
                </span>
              </el-descriptions-item>
              <el-descriptions-item label="总耗时">
                {{ formatDuration(detail.total_ms) }}
                <span class="text-small text-secondary">
                  （检索 {{ formatDuration(detail.retrieval_ms) }} / 生成
                  {{ formatDuration(detail.generation_ms) }}）
                </span>
              </el-descriptions-item>
              <el-descriptions-item label="生成模型">
                {{ detail.model_name || '—' }}
              </el-descriptions-item>
              <el-descriptions-item label="模型调用次数">
                {{ detail.llm_calls }} 次（执行步数 {{ detail.agent_steps }}）
              </el-descriptions-item>
            </el-descriptions>

            <!-- 回答全文 -->
            <div class="section-title qa-records__block">回答全文</div>
            <pre v-if="detail.answer" class="qa-records__answer">{{ detail.answer }}</pre>
            <p v-else class="text-small text-secondary">—（本次未保存回答内容）</p>

            <!-- 引用来源 -->
            <div class="section-title qa-records__block">
              引用来源（{{ detail.refs.length }}）
            </div>
            <template v-if="detail.refs.length">
              <el-table :data="detail.refs" size="small" border>
                <el-table-column prop="rank" label="序号" width="70" align="right" />
                <el-table-column label="文档标题" min-width="220" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.doc_title || '—' }}</template>
                </el-table-column>
                <el-table-column label="归口部门" width="130">
                  <template #default="{ row }">{{ row.department || '—' }}</template>
                </el-table-column>
                <el-table-column label="页码（原书印刷页）" width="160" align="right">
                  <template #default="{ row }">{{ row.page_number ?? '—' }}</template>
                </el-table-column>
                <el-table-column label="得分" width="100" align="right">
                  <template #default="{ row }">{{ row.score.toFixed(3) }}</template>
                </el-table-column>
              </el-table>
              <p class="text-small text-secondary qa-records__note">
                页码为文档拆分前的原书印刷页，可与纸质原文或 PDF 直接核对；列表按召回排名（rank）升序排列。
              </p>
            </template>
            <p v-else class="text-small text-secondary">—（本次未召回到任何资料）</p>

            <!-- 节点执行记录 -->
            <div class="section-title qa-records__block">
              节点执行记录（{{ detail.runs.length }}）
            </div>
            <el-table v-if="detail.runs.length" :data="detail.runs" size="small" border>
              <el-table-column label="节点" width="150" show-overflow-tooltip>
                <template #default="{ row }">{{ row.label || row.node || '—' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag size="small" effect="plain" :type="RUN_STATUS_TAG[row.status] ?? 'info'">
                    {{ RUN_STATUS_LABEL[row.status] ?? row.status }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="耗时" width="100" align="right">
                <template #default="{ row }">{{ formatDuration(row.elapsed_ms) }}</template>
              </el-table-column>
              <el-table-column prop="llm_calls" label="模型调用" width="100" align="right" />
              <el-table-column label="说明" min-width="260" show-overflow-tooltip>
                <template #default="{ row }">{{ row.detail || '—' }}</template>
              </el-table-column>
            </el-table>
            <p v-else class="text-small text-secondary">—（本次未记录节点执行明细）</p>

            <!-- 核验结论 -->
            <div class="section-title qa-records__block">核验结论</div>
            <el-descriptions :column="1" border size="small">
              <el-descriptions-item label="核验结果">
                <StatusTag kind="verify" :code="verifyCode(detail.verify_passed)" />
              </el-descriptions-item>
              <el-descriptions-item label="核验说明">
                <ul v-if="verifyNotes.length" class="qa-records__notes">
                  <li v-for="(note, index) in verifyNotes" :key="index">{{ note }}</li>
                </ul>
                <span v-else>—（无待确认项）</span>
              </el-descriptions-item>
            </el-descriptions>

            <!-- 路由决策 -->
            <div class="section-title qa-records__block">路由决策</div>
            <el-descriptions v-if="routeView" :column="2" border size="small">
              <el-descriptions-item label="路由来源">
                {{ dictLabel(ROUTE_SOURCE_LABEL, routeView.source) }}
              </el-descriptions-item>
              <el-descriptions-item label="复杂度">
                {{ dictLabel(COMPLEXITY_LABEL, routeView.complexity) }}
              </el-descriptions-item>
              <el-descriptions-item label="参与智能体">
                {{
                  routeView.agents.length
                    ? routeView.agents.map((agent) => categoryLabel(agent)).join('、')
                    : '—'
                }}
              </el-descriptions-item>
              <el-descriptions-item label="命中领域">
                {{
                  routeView.domains.length
                    ? routeView.domains.map((domain) => categoryLabel(domain)).join('、')
                    : '—'
                }}
              </el-descriptions-item>
              <el-descriptions-item label="主领域">
                {{ categoryLabel(routeView.primaryDomain) }}
              </el-descriptions-item>
              <el-descriptions-item label="路由风险等级">
                <StatusTag v-if="routeView.riskLevel" kind="risk" :code="routeView.riskLevel" />
                <span v-else>—</span>
              </el-descriptions-item>
              <el-descriptions-item label="是否跨领域">
                {{ yesNo(routeView.isCrossDomain) }}
              </el-descriptions-item>
              <el-descriptions-item label="是否启用兜底路由">
                {{ yesNo(routeView.fallbackUsed) }}
              </el-descriptions-item>
              <el-descriptions-item label="路由置信度">
                {{ routeView.confidence === null ? '—' : routeView.confidence.toFixed(2) }}
              </el-descriptions-item>
              <el-descriptions-item label="路由耗时">
                {{ formatDuration(routeView.elapsedMs) }}
              </el-descriptions-item>
              <el-descriptions-item label="路由依据" :span="2">
                {{ routeView.reason || '—' }}
              </el-descriptions-item>
            </el-descriptions>
            <p v-else class="text-small text-secondary">—（本次未保存路由决策）</p>

            <template v-if="routeView && routeView.plans.length">
              <div class="text-small text-secondary qa-records__note">下发给各智能体的子任务</div>
              <el-table :data="routeView.plans" size="small" border>
                <el-table-column label="智能体" width="150">
                  <template #default="{ row }">{{ categoryLabel(row.agent) }}</template>
                </el-table-column>
                <el-table-column
                  prop="subQuestion"
                  label="子问题"
                  min-width="260"
                  show-overflow-tooltip
                />
              </el-table>
            </template>

            <!-- 用户反馈 -->
            <div class="section-title qa-records__block">
              用户反馈（{{ detail.feedbacks.length }}）
            </div>
            <el-table v-if="detail.feedbacks.length" :data="detail.feedbacks" size="small" border>
              <el-table-column prop="id" label="ID" width="80" align="right" />
              <el-table-column label="类型" width="100">
                <template #default="{ row }">
                  <StatusTag kind="rating" :code="row.rating" />
                </template>
              </el-table-column>
              <el-table-column label="原因" width="130">
                <template #default="{ row }">{{ reasonLabel(row.reason_code) }}</template>
              </el-table-column>
              <el-table-column label="备注" min-width="220" show-overflow-tooltip>
                <template #default="{ row }">{{ row.comment || '—' }}</template>
              </el-table-column>
              <el-table-column label="处理状态" width="110">
                <template #default="{ row }">
                  <StatusTag kind="handled" :code="String(row.handled)" />
                </template>
              </el-table-column>
              <el-table-column label="处理时间" width="150">
                <template #default="{ row }">{{ formatDateTime(row.handled_at) }}</template>
              </el-table-column>
              <el-table-column label="提交时间" width="150">
                <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
              </el-table-column>
            </el-table>
            <p v-else class="text-small text-secondary">—（本条问答暂无用户反馈）</p>
          </template>
        </DataState>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped lang="scss">
.qa-records {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.qa-records__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding-bottom: var(--space-sm);
}

.qa-records__list {
  padding: 0 var(--space-lg) var(--space-lg);
}

.table-scroll {
  overflow-x: auto;

  :deep(.el-table) {
    min-width: 1180px;
  }
}

.qa-records__detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-md);
  padding-bottom: var(--space-lg);
}

.qa-records__block {
  margin-top: var(--space-sm);
}

.qa-records__answer {
  margin: 0;
  padding: var(--space-md);
  font-family: inherit;
  font-size: 13.5px;
  line-height: 1.75;
  white-space: pre-wrap;
  word-break: break-word;
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-left: 3px solid var(--c-primary);
  border-radius: var(--radius-base);
}

.qa-records__note {
  margin: var(--space-sm) 0 0;
}

.qa-records__notes {
  margin: 0;
  padding-left: 18px;
  font-size: 13px;
  line-height: 1.7;

  li::marker {
    color: var(--c-primary-border);
  }
}
</style>
