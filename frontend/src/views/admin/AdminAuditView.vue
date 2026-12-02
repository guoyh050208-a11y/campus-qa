<script setup lang="ts">
/**
 * 审计日志（管理端）。
 *
 * 审计日志只追加、不修改、不删除，用于关键操作留痕；
 * 后端在写入前已剔除密码、令牌与完整用户输入，因此本页只提供查询与查看，
 * 不提供任何写操作（没有可点的「删除」「编辑」按钮）。
 */
import { computed, onMounted, reactive, ref } from 'vue'

import { AUDIT_ACTION_LABELS, fetchAuditActions, fetchAuditLogs } from '@/api/adminConsole'
import type { AuditLogItem } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import PaginationBar from '@/components/PaginationBar.vue'

/** 结果取值（与后端校验规则 success|failure 一致） */
const RESULT_OPTIONS = [
  { code: 'success', label: '成功' },
  { code: 'failure', label: '失败' },
]

/** 区间默认时点：起 00:00:00、止 23:59:59，避免只筛到起始日零点 */
const DEFAULT_TIME: [Date, Date] = [
  new Date(2000, 0, 1, 0, 0, 0),
  new Date(2000, 0, 1, 23, 59, 59),
]

// ------------------------------ 列表状态 ------------------------------

const loading = ref(false)
const errorText = ref('')
const items = ref<AuditLogItem[]>([])
const total = ref(0)

const query = reactive({
  page: 1,
  page_size: 10,
  action: '',
  actor: '',
  result: '',
  keyword: '',
})

/** 时间区间：值为 'YYYY-MM-DD HH:mm:ss'，未选择时为 undefined */
const dateRange = ref<[string, string]>()

/** 操作类型选项：取自后端真实取值，不在前端硬编码业务字典 */
const actionOptions = ref<string[]>([])
const actionError = ref('')

// ------------------------------ 详情抽屉 ------------------------------

const detailVisible = ref(false)
const detailRow = ref<AuditLogItem | null>(null)

// ------------------------------ 计算属性 ------------------------------

const isEmpty = computed(() => !loading.value && !errorText.value && items.value.length === 0)

const actionPlaceholder = computed(() => {
  if (actionError.value) return '操作类型加载失败'
  return actionOptions.value.length ? '操作类型' : '暂无操作类型'
})

/** detail 对象逐键展开：键名保留后端原始编码，值转为单值文本 */
const detailEntries = computed<{ key: string; text: string }[]>(() => {
  const detail = detailRow.value?.detail
  if (!detail) return []
  return Object.entries(detail).map(([key, value]) => ({ key, text: formatDetailValue(value) }))
})

// ------------------------------ 数据加载 ------------------------------

async function loadActions() {
  actionError.value = ''
  try {
    actionOptions.value = await fetchAuditActions()
  } catch (error) {
    actionOptions.value = []
    actionError.value = error instanceof ApiError ? error.message : '操作类型加载失败'
  }
}

async function loadLogs() {
  loading.value = true
  errorText.value = ''
  try {
    const params: Parameters<typeof fetchAuditLogs>[0] = {
      page: query.page,
      page_size: query.page_size,
    }
    if (query.action) params.action = query.action
    if (query.actor.trim()) params.actor = query.actor.trim()
    if (query.result) params.result = query.result
    if (query.keyword.trim()) params.keyword = query.keyword.trim()
    if (dateRange.value && dateRange.value.length === 2) {
      // 后端按 datetime 解析，统一成 ISO 形式（空格换成 T）避免歧义
      params.date_from = dateRange.value[0].replace(' ', 'T')
      params.date_to = dateRange.value[1].replace(' ', 'T')
    }

    const result = await fetchAuditLogs(params)
    items.value = result.items
    total.value = result.meta.total
  } catch (error) {
    items.value = []
    total.value = 0
    errorText.value = error instanceof ApiError ? error.message : '加载失败'
  } finally {
    loading.value = false
  }
}

function handleSearch() {
  query.page = 1
  void loadLogs()
}

/** 清空全部筛选条件并重新查询 */
function resetQuery() {
  query.action = ''
  query.actor = ''
  query.result = ''
  query.keyword = ''
  dateRange.value = undefined
  query.page = 1
  void loadLogs()
}

function handlePageChange(page: number) {
  query.page = page
  void loadLogs()
}

function handlePageSizeChange(pageSize: number) {
  query.page_size = pageSize
  query.page = 1
  void loadLogs()
}

function refresh() {
  void loadActions()
  void loadLogs()
}

// ------------------------------ 详情 ------------------------------

function openDetail(row: AuditLogItem) {
  detailRow.value = row
  detailVisible.value = true
}

// ------------------------------ 展示辅助 ------------------------------

function actionLabel(code: string): string {
  return AUDIT_ACTION_LABELS[code] ?? code
}

function resultLabel(code: string): string {
  return RESULT_OPTIONS.find((item) => item.code === code)?.label ?? code
}

/** 格式化单个 detail 值：字符串原样、基本类型转字符串、复合类型序列化该值本身 */
function formatDetailValue(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'string') return value === '' ? '—' : value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return JSON.stringify(value)
}

/** 统一时间格式 YYYY-MM-DD HH:mm */
function formatTime(value: string | null): string {
  return value ? value.replace('T', ' ').slice(0, 16) : '—'
}

onMounted(() => {
  void loadActions()
  void loadLogs()
})
</script>

<template>
  <div class="audit">
    <PageHeader
      title="审计日志"
      description="审计日志只追加、不修改，用于记录关键操作留痕；日志内容不包含密码、令牌与完整用户输入。"
      :breadcrumb="[{ label: '管理概览', to: '/admin' }]"
    />

    <section class="panel audit__panel">
      <div class="panel__header">
        <h2>审计日志</h2>
        <el-button size="small" :loading="loading" @click="refresh">刷新</el-button>
      </div>

      <div class="panel__body audit__filters">
        <el-select
          v-model="query.action"
          :placeholder="actionPlaceholder"
          :disabled="!actionOptions.length"
          clearable
          filterable
          style="width: 200px"
        >
          <el-option
            v-for="code in actionOptions"
            :key="code"
            :label="actionLabel(code)"
            :value="code"
          />
        </el-select>

        <el-input
          v-model="query.actor"
          placeholder="操作人用户名（支持片段）"
          clearable
          style="width: 200px"
          @keyup.enter="handleSearch"
        />

        <el-select v-model="query.result" placeholder="结果" clearable style="width: 120px">
          <el-option
            v-for="item in RESULT_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>

        <el-input
          v-model="query.keyword"
          placeholder="关键词（操作编码 / 对象 ID / IP）"
          clearable
          style="width: 240px"
          @keyup.enter="handleSearch"
        />

        <el-date-picker
          v-model="dateRange"
          type="datetimerange"
          value-format="YYYY-MM-DD HH:mm:ss"
          :default-time="DEFAULT_TIME"
          range-separator="至"
          start-placeholder="开始时间"
          end-placeholder="结束时间"
          style="width: 360px"
        />

        <el-button type="primary" @click="handleSearch">查询</el-button>
        <el-button @click="resetQuery">重置</el-button>
      </div>

      <el-alert
        v-if="actionError"
        type="warning"
        :closable="false"
        show-icon
        title="操作类型清单加载失败"
        :description="`${actionError}（仍可按操作人、结果、关键词与时间区间查询）`"
        class="audit__notice"
      />

      <div class="audit__state">
        <DataState
          :loading="loading"
          :error="errorText"
          :empty="isEmpty"
          empty-title="没有符合条件的审计日志"
          empty-hint="可以放宽或清空筛选条件后重新查询；日志只追加，历史记录不会被删除。"
          min-height="180px"
          @retry="loadLogs"
        >
          <div class="table-scroll">
            <el-table :data="items" border stripe size="default">
              <el-table-column prop="id" label="ID" width="80" />
              <el-table-column label="时间" width="150">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="操作" min-width="180">
                <template #default="{ row }">
                  <div>{{ actionLabel(row.action) }}</div>
                  <div class="text-small text-secondary mono">{{ row.action }}</div>
                </template>
              </el-table-column>
              <el-table-column label="操作人" width="120">
                <template #default="{ row }">{{ row.actor_username || '—' }}</template>
              </el-table-column>
              <el-table-column label="对象类型" width="110">
                <template #default="{ row }">{{ row.target_type || '—' }}</template>
              </el-table-column>
              <el-table-column label="对象 ID" width="120">
                <template #default="{ row }">
                  <span class="mono">{{ row.target_id || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="来源 IP" width="130">
                <template #default="{ row }">
                  <span class="mono">{{ row.ip || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="结果" width="90">
                <template #default="{ row }">
                  <span
                    class="audit__result"
                    :class="
                      row.result === 'success' ? 'audit__result--success' : 'audit__result--danger'
                    "
                  >
                    {{ resultLabel(row.result) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="请求 ID" width="170" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono audit__ellipsis">{{ row.request_id || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="110" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" text @click="openDetail(row)">查看详情</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </DataState>
      </div>

      <PaginationBar
        :page="query.page"
        :page-size="query.page_size"
        :total="total"
        :disabled="loading"
        @update:page="handlePageChange"
        @update:page-size="handlePageSizeChange"
      />
    </section>

    <el-drawer v-model="detailVisible" title="审计日志详情" size="46%">
      <div v-if="detailRow" class="audit__detail">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="ID">{{ detailRow.id }}</el-descriptions-item>
          <el-descriptions-item label="时间">
            {{ formatTime(detailRow.created_at) }}
          </el-descriptions-item>
          <el-descriptions-item label="操作">
            {{ actionLabel(detailRow.action) }}
            <span class="text-small text-secondary mono">（{{ detailRow.action }}）</span>
          </el-descriptions-item>
          <el-descriptions-item label="操作人">
            {{ detailRow.actor_username || '—' }}
            <span v-if="detailRow.actor_id !== null" class="text-small text-secondary">
              （ID {{ detailRow.actor_id }}）
            </span>
          </el-descriptions-item>
          <el-descriptions-item label="对象类型">
            {{ detailRow.target_type || '—' }}
          </el-descriptions-item>
          <el-descriptions-item label="对象 ID">
            <span class="mono">{{ detailRow.target_id || '—' }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="来源 IP">
            <span class="mono">{{ detailRow.ip || '—' }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="结果">
            <span
              class="audit__result"
              :class="
                detailRow.result === 'success'
                  ? 'audit__result--success'
                  : 'audit__result--danger'
              "
            >
              {{ resultLabel(detailRow.result) }}
            </span>
          </el-descriptions-item>
          <el-descriptions-item label="请求 ID">
            <span class="mono">{{ detailRow.request_id || '—' }}</span>
          </el-descriptions-item>
        </el-descriptions>

        <div class="section-title audit__detail-title">明细字段（detail）</div>

        <el-table v-if="detailEntries.length" :data="detailEntries" border size="small">
          <el-table-column label="字段" width="180">
            <template #default="{ row }">
              <span class="mono">{{ row.key }}</span>
            </template>
          </el-table-column>
          <el-table-column label="值" min-width="240">
            <template #default="{ row }">
              <span class="audit__detail-value">{{ row.text }}</span>
            </template>
          </el-table-column>
        </el-table>

        <p v-else class="text-small text-secondary">
          该条日志没有附加明细字段，关键信息已在上方各字段中体现。
        </p>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped lang="scss">
.audit {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.audit__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding-bottom: var(--space-sm);
}

.audit__notice {
  margin: 0 var(--space-lg) var(--space-sm);
}

.audit__state {
  min-height: 180px;
}

/* 加载 / 失败 / 空状态留出与表格一致的左右边距 */
.audit__state :deep(.data-state__block),
.audit__state :deep(.data-state__skeleton) {
  margin: var(--space-sm) var(--space-lg) var(--space-lg);
}

/* 小屏横向滚动：表格保持列宽可读，不压缩成多行文字 */
.table-scroll {
  overflow-x: auto;
}

.table-scroll :deep(.el-table) {
  min-width: 1300px;
}

.audit__result {
  font-size: 12px;
}

.audit__result--success {
  color: var(--c-success);
}

.audit__result--danger {
  color: var(--c-danger);
}

.audit__ellipsis {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.audit__detail-title {
  margin-top: var(--space-xl);
}

.audit__detail-value {
  font-size: 12.5px;
  line-height: 1.6;
  word-break: break-word;
  white-space: pre-wrap;
}

/* 分页条位于面板底部，跟随面板圆角 */
.audit__panel :deep(.pagination-bar) {
  border-radius: 0 0 var(--radius-md) var(--radius-md);
}
</style>
