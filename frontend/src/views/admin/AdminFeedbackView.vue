<script setup lang="ts">
/**
 * 管理端 · 用户反馈
 *
 * 展示学生对回答的评价（有帮助 / 待改进）、反馈原因分类与处理进度，
 * 管理员可在此把反馈标记为已处理或恢复为待处理，处理说明写入审计日志。
 */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'

import { fetchFeedbackList, fetchFeedbackSummary, handleFeedback } from '@/api/adminConsole'
import type { FeedbackListItem, FeedbackQuery, FeedbackSummary } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import StatusTag from '@/components/StatusTag.vue'
import { AFFAIRS_CATEGORIES } from '@/config/affairs'
import { FEEDBACK_REASONS } from '@/config/feedback'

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

const RATING_OPTIONS = [
  { code: 'like', label: '有帮助' },
  { code: 'dislike', label: '待改进' },
]

/** 处理状态：'' 表示不限 */
const HANDLED_OPTIONS = [
  { code: 'false', label: '待处理' },
  { code: 'true', label: '已处理' },
]

/** 反馈原因分类：与学生端点踩表单共用同一份字典，避免编码不一致导致筛不到数据 */
const REASON_OPTIONS = FEEDBACK_REASONS

// ------------------------------ 统计概览 ------------------------------

const summary = ref<FeedbackSummary | null>(null)
const summaryLoading = ref(false)
const summaryError = ref('')

/** 概览卡片：数据未取到时统一显示占位符，不用 0 冒充真实数据 */
const statItems = computed(() => {
  const data = summary.value
  return [
    { label: '反馈总数', value: data ? String(data.total) : '—' },
    { label: '有帮助', value: data ? String(data.like) : '—' },
    { label: '待改进', value: data ? String(data.dislike) : '—' },
    { label: '已处理', value: data ? String(data.handled) : '—' },
    { label: '待处理', value: data ? String(data.unhandled) : '—' },
    {
      label: '满意度',
      // 尚无反馈时后端返回 0，此时不展示百分比，避免误读为「满意度为 0」
      value: data && data.total > 0 ? `${(data.satisfaction_rate * 100).toFixed(1)}%` : '—',
    },
  ]
})

const reasonRows = computed(() => summary.value?.by_reason ?? [])

async function loadSummary() {
  summaryLoading.value = true
  summaryError.value = ''
  try {
    summary.value = await fetchFeedbackSummary()
  } catch (error) {
    summaryError.value = error instanceof ApiError ? error.message : '统计数据加载失败'
    summary.value = null
  } finally {
    summaryLoading.value = false
  }
}

// ------------------------------ 列表状态 ------------------------------

interface FeedbackFilters {
  rating: string
  handled: string
  reason_code: string
  keyword: string
  /** [开始时间, 结束时间]，未选择时为 undefined */
  date_range: string[] | undefined
}

function createFilters(): FeedbackFilters {
  return {
    rating: '',
    handled: '',
    reason_code: '',
    keyword: '',
    date_range: undefined,
  }
}

const filters = reactive<FeedbackFilters>(createFilters())
const items = ref<FeedbackListItem[]>([])
const loading = ref(false)
const errorText = ref('')
const page = ref(1)
const pageSize = ref(10)
const total = ref(0)

/** 正在提交处理状态的反馈 ID，避免重复点击 */
const handlingId = ref<number | null>(null)

/** 已展开全文的问题所在行 */
const expandedIds = ref<number[]>([])

/** 重置筛选时抑制 watch 触发的重复请求 */
let skipFilterWatch = false

async function loadFeedback() {
  loading.value = true
  errorText.value = ''
  try {
    const params: FeedbackQuery = { page: page.value, page_size: pageSize.value }
    if (filters.rating) params.rating = filters.rating
    if (filters.handled) params.handled = filters.handled === 'true'
    if (filters.reason_code) params.reason_code = filters.reason_code
    const keyword = filters.keyword.trim()
    if (keyword) params.keyword = keyword
    if (Array.isArray(filters.date_range) && filters.date_range.length === 2) {
      params.date_from = filters.date_range[0]
      params.date_to = filters.date_range[1]
    }

    const result = await fetchFeedbackList(params)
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
  void loadFeedback()
}

function resetFilters() {
  skipFilterWatch = true
  Object.assign(filters, createFilters())
  page.value = 1
  void loadFeedback()
  void nextTick(() => {
    skipFilterWatch = false
  })
}

function handlePageChange(value: number) {
  page.value = value
  void loadFeedback()
}

function handlePageSizeChange(value: number) {
  pageSize.value = value
  page.value = 1
  void loadFeedback()
}

function toggleQuestion(id: number) {
  const index = expandedIds.value.indexOf(id)
  if (index >= 0) expandedIds.value.splice(index, 1)
  else expandedIds.value.push(id)
}

// 下拉与时间条件变化后即时查询；关键词输入框仍由回车或「查询」按钮触发
watch(
  () => [filters.rating, filters.handled, filters.reason_code, filters.date_range],
  () => {
    if (skipFilterWatch) return
    search()
  },
)

// ------------------------------ 处理反馈 ------------------------------

/** 提交处理状态；note 仅在标记已处理时由管理员填写，可留空 */
async function submitHandle(row: FeedbackListItem, handled: boolean, note: string | null) {
  handlingId.value = row.id
  try {
    await handleFeedback(row.id, { handled, note })
    ElMessage.success(handled ? '已标记为已处理' : '已标记为待处理')
    await Promise.all([loadFeedback(), loadSummary()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '操作失败，请稍后重试')
  } finally {
    handlingId.value = null
  }
}

async function markHandled(row: FeedbackListItem) {
  let note = ''
  try {
    const { value } = await ElMessageBox.prompt(
      '处理说明会写入审计日志，便于后续追溯；如无需说明可直接确认（最多 255 字）。',
      `标记反馈 #${row.id} 为已处理`,
      {
        confirmButtonText: '确认标记',
        cancelButtonText: '取消',
        inputType: 'textarea',
        inputPlaceholder: '例如：已核对《学生手册》2025 版第 87 页，知识库资料已更新',
        inputValidator: (value: string) => (value ?? '').length <= 255 || '处理说明不超过 255 字',
      },
    )
    note = value.trim()
  } catch {
    // 取消或关闭对话框：不改变处理状态
    return
  }
  await submitHandle(row, true, note.length ? note : null)
}

async function markUnhandled(row: FeedbackListItem) {
  try {
    await ElMessageBox.confirm(
      `将反馈 #${row.id} 恢复为「待处理」，已记录的处理时间会被清空。`,
      '标记为待处理',
      { type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消' },
    )
  } catch {
    // 取消或关闭对话框：不改变处理状态
    return
  }
  await submitHandle(row, false, null)
}

// ------------------------------ 展示辅助 ------------------------------

function categoryLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return CATEGORY_OPTIONS.find((item) => item.code === code)?.label ?? code
}

function reasonLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return REASON_OPTIONS.find((item) => item.code === code)?.label ?? code
}

/** 时间统一格式化为 YYYY-MM-DD HH:mm */
function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

onMounted(() => {
  void Promise.all([loadFeedback(), loadSummary()])
})
</script>

<template>
  <div class="fb">
    <PageHeader
      title="用户反馈"
      description="汇总学生对回答的评价与原因分类，跟进处理并留下处理说明。"
      :breadcrumb="[{ label: '管理后台', to: '/admin' }, { label: '用户反馈' }]"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="search">刷新列表</el-button>
      </template>
    </PageHeader>

    <!-- 概览：总数、评价构成、处理进度与原因分类 -->
    <section class="panel">
      <div class="panel__header">
        <h2>反馈概览</h2>
        <div class="fb__header-actions">
          <span class="text-small text-secondary">数据来自后端实时统计</span>
          <el-button size="small" :loading="summaryLoading" @click="loadSummary">刷新</el-button>
        </div>
      </div>

      <div class="panel__body">
        <DataState
          :loading="summaryLoading"
          :error="summaryError"
          :empty="!summary"
          :skeleton-rows="2"
          min-height="120px"
          empty-title="暂无反馈数据"
          empty-hint="学生尚未对回答做出评价，或统计接口暂不可用。"
          @retry="loadSummary"
        >
          <div class="fb__stats">
            <div v-for="item in statItems" :key="item.label" class="stat">
              <span class="stat__label">{{ item.label }}</span>
              <strong class="stat__value">{{ item.value }}</strong>
            </div>
          </div>

          <div class="fb__reasons">
            <div class="section-title">按原因分类</div>
            <el-table v-if="reasonRows.length" :data="reasonRows" size="small" border>
              <el-table-column label="原因分类" min-width="160">
                <template #default="{ row }">{{ reasonLabel(row.code) }}</template>
              </el-table-column>
              <el-table-column prop="count" label="数量" width="100" align="right" />
            </el-table>
            <p v-else class="text-small text-secondary">—（暂无填写原因的反馈）</p>
          </div>
        </DataState>
      </div>
    </section>

    <!-- 反馈列表 -->
    <section class="panel">
      <div class="panel__header">
        <h2>反馈记录</h2>
        <span class="text-small text-secondary">按记录 ID 倒序，最新反馈在前</span>
      </div>

      <div class="panel__body fb__filters">
        <el-select v-model="filters.rating" placeholder="反馈类型" clearable style="width: 130px">
          <el-option
            v-for="item in RATING_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select v-model="filters.handled" placeholder="处理状态" clearable style="width: 130px">
          <el-option
            v-for="item in HANDLED_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select
          v-model="filters.reason_code"
          placeholder="原因分类"
          clearable
          style="width: 150px"
        >
          <el-option
            v-for="item in REASON_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-input
          v-model="filters.keyword"
          placeholder="按备注文本搜索"
          clearable
          style="width: 220px"
          @keyup.enter="search"
        />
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

      <div class="fb__list">
        <DataState
          :loading="loading"
          :error="errorText"
          :empty="!items.length"
          :skeleton-rows="6"
          empty-title="没有符合条件的反馈"
          empty-hint="可以清空筛选条件或放宽时间区间后重试；如确实没有记录，说明学生尚未提交反馈。"
          @retry="loadFeedback"
        >
          <div class="table-scroll">
            <el-table :data="items" border stripe size="default">
              <el-table-column prop="id" label="ID" width="80" align="right" />
              <el-table-column label="反馈时间" width="150">
                <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="反馈人" width="110">
                <template #default="{ row }">{{ row.user_label || '—' }}</template>
              </el-table-column>
              <el-table-column label="类型" width="100">
                <template #default="{ row }">
                  <StatusTag kind="rating" :code="row.rating" />
                </template>
              </el-table-column>
              <el-table-column label="原因" width="130">
                <template #default="{ row }">{{ reasonLabel(row.reason_code) }}</template>
              </el-table-column>
              <el-table-column label="备注" min-width="200" show-overflow-tooltip>
                <template #default="{ row }">{{ row.comment || '—' }}</template>
              </el-table-column>
              <el-table-column label="被反馈的问题" min-width="260">
                <template #default="{ row }">
                  <a
                    v-if="row.question"
                    href="javascript:void(0)"
                    class="fb__question"
                    :class="{ 'is-clamped': !expandedIds.includes(row.id) }"
                    :title="expandedIds.includes(row.id) ? '点击收起' : '点击展开全文'"
                    @click="toggleQuestion(row.id)"
                  >
                    {{ row.question }}
                  </a>
                  <span v-else class="text-secondary">—</span>
                </template>
              </el-table-column>
              <el-table-column label="领域" width="130">
                <template #default="{ row }">{{ categoryLabel(row.category) }}</template>
              </el-table-column>
              <el-table-column label="处理状态" width="110">
                <template #default="{ row }">
                  <StatusTag kind="handled" :code="String(row.handled)" />
                </template>
              </el-table-column>
              <el-table-column label="处理时间" width="150">
                <template #default="{ row }">{{ formatDateTime(row.handled_at) }}</template>
              </el-table-column>
              <el-table-column label="操作" width="130" fixed="right">
                <template #default="{ row }">
                  <el-button
                    v-if="!row.handled"
                    size="small"
                    text
                    :loading="handlingId === row.id"
                    @click="markHandled(row)"
                  >
                    标记已处理
                  </el-button>
                  <el-button
                    v-else
                    size="small"
                    text
                    :loading="handlingId === row.id"
                    @click="markUnhandled(row)"
                  >
                    标记待处理
                  </el-button>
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
  </div>
</template>

<style scoped lang="scss">
.fb {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.fb__header-actions {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
}

.fb__stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--space-md);
}

.stat {
  padding: var(--space-md);
  background: var(--c-bg-subtle);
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
}

.fb__reasons {
  margin-top: var(--space-lg);
}

.fb__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding-bottom: var(--space-sm);
}

.fb__list {
  padding: 0 var(--space-lg) var(--space-lg);
}

.table-scroll {
  overflow-x: auto;

  :deep(.el-table) {
    min-width: 1200px;
  }
}

.fb__question {
  display: block;
  white-space: pre-wrap;
  word-break: break-word;

  &.is-clamped {
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
}
</style>
