<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { fetchStatsOverview } from '@/api/adminConsole'
import type { StatsOverview } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import StatusTag from '@/components/StatusTag.vue'
import { AFFAIRS_CATEGORIES } from '@/config/affairs'
import { FEEDBACK_REASONS } from '@/config/feedback'

/**
 * 检索与模型运行统计。
 *
 * 所有指标均由后端按真实数据表聚合（/admin/stats/overview），前端不做任何换算与估算；
 * 「分布」用数字 + 文字 + 细条形比例条表达，不引入图表库，也不使用彩色卡片。
 */

const EMPTY = '—'

const data = ref<StatsOverview | null>(null)
const loading = ref(false)
const errorText = ref('')

// ------------------------------ 展示字典 ------------------------------

/** 智能体标识 → 中文简称 */
const AGENT_LABELS: Record<string, string> = {
  academic: '教务',
  student_affairs: '学生事务',
  campus_life: '校园生活',
  unknown: '未记录',
}

const ANSWER_STATUS_LABELS: Record<string, string> = {
  answered: '已回答',
  refused: '证据不足拒答',
  failed: '生成失败',
}

const EVIDENCE_STATUS_LABELS: Record<string, string> = {
  sufficient: '证据充分',
  partial: '证据部分',
  insufficient: '证据不足',
  unknown: '未判定',
}

const RISK_LEVEL_LABELS: Record<string, string> = {
  low: '低风险',
  medium: '中风险',
  high: '高风险',
}

/** 路由来源 → 中文（与后端 RouteDecision.source 取值一致） */
const ROUTE_SOURCE_LABELS: Record<string, string> = {
  llm: '模型路由',
  rule: '规则路由',
  jev: 'Jev 判定',
  hybrid: '混合',
  fallback: '兜底',
  unknown: '未记录',
}

/** 点踩原因 → 中文：复用共享字典，保证与学生端点踩表单编码一致 */
const FEEDBACK_REASON_LABELS: Record<string, string> = Object.fromEntries(
  FEEDBACK_REASONS.map((item) => [item.code, item.label]),
)

/** 业务分类 → 中文；复用门户端分类配置，保证同一分类在各页面名称一致 */
const CATEGORY_LABELS: Record<string, string> = Object.fromEntries(
  AFFAIRS_CATEGORIES.map((item) => [item.key, item.title]),
)

// ------------------------------ 格式化 ------------------------------

/** 千分位整数 */
function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return EMPTY
  return value.toLocaleString('zh-CN')
}

/** 小数指标：整数直接展示，小数按指定精度展示（默认 1 位） */
function formatDecimal(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return EMPTY
  return Number.isInteger(value) ? value.toLocaleString('zh-CN') : value.toFixed(digits)
}

/** 毫秒：不足 1 秒按 ms，达到 1 秒按 s */
function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined) return EMPTY
  if (value >= 1000) return `${(value / 1000).toFixed(1)} s`
  return `${Number.isInteger(value) ? value.toLocaleString('zh-CN') : value.toFixed(1)} ms`
}

/** 占比：保留 1 位小数；分母为 0 时不编造数字 */
function formatPercent(value: number, total: number): string {
  if (!total) return EMPTY
  return `${((value / total) * 100).toFixed(1)}%`
}

/** 比例条宽度（0-100%） */
function barWidth(value: number, total: number): string {
  if (!total) return '0%'
  const percent = Math.min(100, Math.max(0, (value / total) * 100))
  return `${percent}%`
}

/** ISO 时间 → 本地时间（后端返回 UTC，需按浏览器时区展示） */
function formatDateTime(value: string | null | undefined): string {
  if (!value) return EMPTY
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return EMPTY
  const pad = (part: number) => String(part).padStart(2, '0')
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  )
}

function categoryLabel(code: string | null | undefined): string {
  if (!code) return EMPTY
  if (code === 'unknown') return '未记录'
  return CATEGORY_LABELS[code] ?? code
}

function agentLabel(code: string): string {
  return AGENT_LABELS[code] ?? code
}

// ------------------------------ 分布行 ------------------------------

/** 分布项：名称 + 数量 + 比例条 + 百分比 */
interface DistributionRow {
  code: string
  label: string
  count: number
  width: string
  percent: string
}

function buildRows(
  items: { code: string; count: number }[] | undefined,
  labelOf: (code: string) => string,
): DistributionRow[] {
  const list = items ?? []
  const total = list.reduce((sum, item) => sum + item.count, 0)
  return list.map((item) => ({
    code: item.code,
    label: labelOf(item.code),
    count: item.count,
    width: barWidth(item.count, total),
    percent: formatPercent(item.count, total),
  }))
}

const answerRows = computed(() =>
  buildRows(data.value?.answer_statuses, (code) => ANSWER_STATUS_LABELS[code] ?? code),
)

const evidenceRows = computed(() =>
  buildRows(data.value?.evidence_statuses, (code) => EVIDENCE_STATUS_LABELS[code] ?? code),
)

const categoryRows = computed(() => buildRows(data.value?.categories, categoryLabel))

const riskRows = computed(() =>
  buildRows(data.value?.risk_levels, (code) => RISK_LEVEL_LABELS[code] ?? code),
)

const routeRows = computed(() =>
  buildRows(data.value?.route_sources, (code) => ROUTE_SOURCE_LABELS[code] ?? code),
)

const reasonRows = computed(() =>
  buildRows(data.value?.feedback.by_reason, (code) => FEEDBACK_REASON_LABELS[code] ?? code),
)

/** 检索日志按智能体聚合 */
const retrievalRows = computed(() => {
  const list = data.value?.retrieval.by_agent ?? []
  const total = list.reduce((sum, item) => sum + item.count, 0)
  return list.map((item) => ({
    code: item.agent,
    label: agentLabel(item.agent),
    count: item.count,
    width: barWidth(item.count, total),
    percent: formatPercent(item.count, total),
  }))
})

/** 智能体处理量：次数 + 平均耗时 + 平均步数 + 次数占比 */
const agentRows = computed(() => {
  const list = data.value?.agents ?? []
  const total = list.reduce((sum, item) => sum + item.runs, 0)
  return list.map((item) => ({
    code: item.agent,
    label: agentLabel(item.agent),
    runs: item.runs,
    avgTotal: formatMs(item.avg_total_ms),
    avgSteps: formatDecimal(item.avg_steps, 2),
    width: barWidth(item.runs, total),
    percent: formatPercent(item.runs, total),
  }))
})

/** 满意度：分母为 0 时不给百分比 */
const satisfactionText = computed(() => {
  const feedback = data.value?.feedback
  if (!feedback || !feedback.total) return EMPTY
  return `${(feedback.satisfaction_rate * 100).toFixed(1)}%`
})

// ------------------------------ 数据加载 ------------------------------

async function load() {
  loading.value = true
  errorText.value = ''
  try {
    data.value = await fetchStatsOverview()
  } catch (error) {
    data.value = null
    errorText.value = error instanceof ApiError ? error.message : '加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="stats">
    <PageHeader
      title="检索与模型统计"
      description="知识库规模、问答耗时、检索召回与智能体使用情况，全部指标由后端按真实数据聚合，不含估算值。"
    >
      <template #actions>
        <span v-if="data" class="text-small text-secondary">
          数据生成时间：{{ formatDateTime(data.generated_at) }}
        </span>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <DataState
      :loading="loading"
      :error="errorText"
      :empty="!data"
      empty-title="暂无运行统计"
      empty-hint="后端尚未返回统计数据。系统刚部署时，请先上传并索引知识文档、产生问答记录后再查看。"
      @retry="load"
    >
      <div v-if="data" class="stats__body">
        <!-- 知识库 -->
        <section class="panel">
          <div class="panel__header">
            <h2>知识库</h2>
            <span class="text-small text-secondary">文档与分块规模</span>
          </div>
          <div class="panel__body">
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">文档总数</span>
                <strong class="stat__value">{{ formatNumber(data.knowledge.documents) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">生效中</span>
                <strong class="stat__value">
                  {{ formatNumber(data.knowledge.effective_documents) }}
                </strong>
              </div>
              <div class="stat">
                <span class="stat__label">已索引</span>
                <strong class="stat__value">
                  {{ formatNumber(data.knowledge.indexed_documents) }}
                </strong>
              </div>
              <div class="stat">
                <span class="stat__label">索引失败</span>
                <strong class="stat__value">{{ formatNumber(data.knowledge.failed_documents) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">分块总数</span>
                <strong class="stat__value">{{ formatNumber(data.knowledge.chunks) }}</strong>
              </div>
            </div>
          </div>
        </section>

        <!-- 问答概况 -->
        <section class="panel">
          <div class="panel__header">
            <h2>问答概况</h2>
            <span class="text-small text-secondary">耗时 ≥ 1000 ms 时以秒显示</span>
          </div>
          <div class="panel__body">
            <div class="section-title">问答量</div>
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">总问答数</span>
                <strong class="stat__value">{{ formatNumber(data.qa.total) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">已回答</span>
                <strong class="stat__value">{{ formatNumber(data.qa.answered) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">拒答</span>
                <strong class="stat__value">{{ formatNumber(data.qa.refused) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">失败</span>
                <strong class="stat__value">{{ formatNumber(data.qa.failed) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">近 24 小时</span>
                <strong class="stat__value">{{ formatNumber(data.qa.last_24h) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">近 7 天</span>
                <strong class="stat__value">{{ formatNumber(data.qa.last_7d) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">跨领域提问</span>
                <strong class="stat__value">{{ formatNumber(data.qa.cross_domain) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">模型调用总次数</span>
                <strong class="stat__value">{{ formatNumber(data.qa.llm_calls) }}</strong>
              </div>
            </div>

            <div class="section-title stats__sub">响应耗时</div>
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">平均总耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.avg_total_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均检索耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.avg_retrieval_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均生成耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.avg_generation_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均核验耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.avg_verify_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">P95 总耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.p95_total_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">最大总耗时</span>
                <strong class="stat__value">{{ formatMs(data.qa.max_total_ms) }}</strong>
              </div>
            </div>
          </div>
        </section>

        <!-- 检索 -->
        <section class="panel">
          <div class="panel__header">
            <h2>检索</h2>
            <span class="text-small text-secondary">稠密检索 + BM25 稀疏检索 + RRF 融合</span>
          </div>
          <div class="panel__body">
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">检索次数</span>
                <strong class="stat__value">{{ formatNumber(data.retrieval.queries) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均稠密召回数</span>
                <strong class="stat__value">{{ formatDecimal(data.retrieval.avg_dense_top_k) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均稀疏召回数</span>
                <strong class="stat__value">
                  {{ formatDecimal(data.retrieval.avg_sparse_top_k) }}
                </strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均融合条数</span>
                <strong class="stat__value">{{ formatDecimal(data.retrieval.avg_fused_count) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均最终条数</span>
                <strong class="stat__value">{{ formatDecimal(data.retrieval.avg_final_count) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">平均耗时</span>
                <strong class="stat__value">{{ formatMs(data.retrieval.avg_elapsed_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">最大耗时</span>
                <strong class="stat__value">{{ formatMs(data.retrieval.max_elapsed_ms) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">启用重排次数</span>
                <strong class="stat__value">{{ formatNumber(data.retrieval.rerank_used) }}</strong>
              </div>
            </div>

            <div class="section-title stats__sub">各智能体检索次数</div>
            <DataState
              :empty="!retrievalRows.length"
              empty-title="暂无检索记录"
              empty-hint="还没有产生检索日志，完成一次事务问答后即可看到各智能体的召回次数。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="retrievalRows" border stripe size="default">
                  <el-table-column label="智能体" width="160">
                    <template #default="{ row }">{{ row.label }}</template>
                  </el-table-column>
                  <el-table-column label="检索次数" width="140">
                    <template #default="{ row }">{{ formatNumber(row.count) }}</template>
                  </el-table-column>
                  <el-table-column label="占比" min-width="240">
                    <template #default="{ row }">
                      <div class="ratio">
                        <span class="ratio__track">
                          <span class="ratio__fill" :style="{ width: row.width }" />
                        </span>
                        <span class="ratio__text">{{ row.percent }}</span>
                      </div>
                    </template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>

        <!-- 智能体使用 -->
        <section class="panel">
          <div class="panel__header">
            <h2>智能体使用</h2>
            <span class="text-small text-secondary">按问答记录中的路由结果统计</span>
          </div>
          <div class="panel__body">
            <DataState
              :empty="!agentRows.length"
              empty-title="暂无智能体调用记录"
              empty-hint="系统尚未路由到任何智能体，产生问答后这里会显示各智能体的处理量与耗时。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="agentRows" border stripe size="default">
                  <el-table-column label="智能体" width="140">
                    <template #default="{ row }">{{ row.label }}</template>
                  </el-table-column>
                  <el-table-column label="处理次数" width="120">
                    <template #default="{ row }">{{ formatNumber(row.runs) }}</template>
                  </el-table-column>
                  <el-table-column label="平均总耗时" width="140">
                    <template #default="{ row }">{{ row.avgTotal }}</template>
                  </el-table-column>
                  <el-table-column label="平均步数" width="110">
                    <template #default="{ row }">{{ row.avgSteps }}</template>
                  </el-table-column>
                  <el-table-column label="次数占比" min-width="240">
                    <template #default="{ row }">
                      <div class="ratio">
                        <span class="ratio__track">
                          <span class="ratio__fill" :style="{ width: row.width }" />
                        </span>
                        <span class="ratio__text">{{ row.percent }}</span>
                      </div>
                    </template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>

        <!-- 分布 -->
        <section class="panel">
          <div class="panel__header">
            <h2>分布</h2>
            <span class="text-small text-secondary">同一指标内的占比，分母为该分布的记录总数</span>
          </div>
          <div class="panel__body">
            <div class="stats__dists">
              <div class="dist-block">
                <div class="section-title">回答状态</div>
                <DataState
                  :empty="!answerRows.length"
                  empty-title="暂无问答记录"
                  min-height="60px"
                >
                  <div class="dist">
                    <div class="dist__head">
                      <span>状态</span>
                      <span class="dist__num">数量</span>
                      <span>占比</span>
                      <span class="dist__num">百分比</span>
                    </div>
                    <div v-for="row in answerRows" :key="row.code" class="dist__row">
                      <StatusTag kind="answer" :code="row.code" :label="row.label" />
                      <span class="dist__num">{{ formatNumber(row.count) }}</span>
                      <span class="dist__bar">
                        <span class="dist__bar-fill" :style="{ width: row.width }" />
                      </span>
                      <span class="dist__num dist__percent">{{ row.percent }}</span>
                    </div>
                  </div>
                </DataState>
              </div>

              <div class="dist-block">
                <div class="section-title">证据充分性</div>
                <DataState
                  :empty="!evidenceRows.length"
                  empty-title="暂无证据判定记录"
                  min-height="60px"
                >
                  <div class="dist">
                    <div class="dist__head">
                      <span>状态</span>
                      <span class="dist__num">数量</span>
                      <span>占比</span>
                      <span class="dist__num">百分比</span>
                    </div>
                    <div v-for="row in evidenceRows" :key="row.code" class="dist__row">
                      <StatusTag kind="evidence" :code="row.code" :label="row.label" />
                      <span class="dist__num">{{ formatNumber(row.count) }}</span>
                      <span class="dist__bar">
                        <span class="dist__bar-fill" :style="{ width: row.width }" />
                      </span>
                      <span class="dist__num dist__percent">{{ row.percent }}</span>
                    </div>
                  </div>
                </DataState>
              </div>

              <div class="dist-block">
                <div class="section-title">业务分类</div>
                <DataState
                  :empty="!categoryRows.length"
                  empty-title="暂无分类记录"
                  min-height="60px"
                >
                  <div class="dist">
                    <div class="dist__head">
                      <span>分类</span>
                      <span class="dist__num">数量</span>
                      <span>占比</span>
                      <span class="dist__num">百分比</span>
                    </div>
                    <div v-for="row in categoryRows" :key="row.code" class="dist__row">
                      <span>{{ row.label }}</span>
                      <span class="dist__num">{{ formatNumber(row.count) }}</span>
                      <span class="dist__bar">
                        <span class="dist__bar-fill" :style="{ width: row.width }" />
                      </span>
                      <span class="dist__num dist__percent">{{ row.percent }}</span>
                    </div>
                  </div>
                </DataState>
              </div>

              <div class="dist-block">
                <div class="section-title">风险等级</div>
                <DataState
                  :empty="!riskRows.length"
                  empty-title="暂无风险等级记录"
                  min-height="60px"
                >
                  <div class="dist">
                    <div class="dist__head">
                      <span>等级</span>
                      <span class="dist__num">数量</span>
                      <span>占比</span>
                      <span class="dist__num">百分比</span>
                    </div>
                    <div v-for="row in riskRows" :key="row.code" class="dist__row">
                      <StatusTag kind="risk" :code="row.code" :label="row.label" />
                      <span class="dist__num">{{ formatNumber(row.count) }}</span>
                      <span class="dist__bar">
                        <span class="dist__bar-fill" :style="{ width: row.width }" />
                      </span>
                      <span class="dist__num dist__percent">{{ row.percent }}</span>
                    </div>
                  </div>
                </DataState>
              </div>

              <div class="dist-block">
                <div class="section-title">路由来源</div>
                <DataState
                  :empty="!routeRows.length"
                  empty-title="暂无路由记录"
                  min-height="60px"
                >
                  <div class="dist">
                    <div class="dist__head">
                      <span>来源</span>
                      <span class="dist__num">数量</span>
                      <span>占比</span>
                      <span class="dist__num">百分比</span>
                    </div>
                    <div v-for="row in routeRows" :key="row.code" class="dist__row">
                      <span>{{ row.label }}</span>
                      <span class="dist__num">{{ formatNumber(row.count) }}</span>
                      <span class="dist__bar">
                        <span class="dist__bar-fill" :style="{ width: row.width }" />
                      </span>
                      <span class="dist__num dist__percent">{{ row.percent }}</span>
                    </div>
                  </div>
                </DataState>
              </div>
            </div>
          </div>
        </section>

        <!-- 核验 -->
        <section class="panel">
          <div class="panel__header">
            <h2>核验</h2>
            <span class="text-small text-secondary">回答生成后的证据核验结果</span>
          </div>
          <div class="panel__body">
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">通过</span>
                <strong class="stat__value">{{ formatNumber(data.verification.passed) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">有疑点</span>
                <strong class="stat__value">{{ formatNumber(data.verification.failed) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">未核验</span>
                <strong class="stat__value">{{ formatNumber(data.verification.unchecked) }}</strong>
              </div>
            </div>
          </div>
        </section>

        <!-- 用户反馈 -->
        <section class="panel">
          <div class="panel__header">
            <h2>用户反馈</h2>
            <span class="text-small text-secondary">满意度 = 有帮助 / 反馈总数</span>
          </div>
          <div class="panel__body">
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">反馈总数</span>
                <strong class="stat__value">{{ formatNumber(data.feedback.total) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">有帮助</span>
                <strong class="stat__value">{{ formatNumber(data.feedback.like) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">待改进</span>
                <strong class="stat__value">{{ formatNumber(data.feedback.dislike) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">已处理</span>
                <strong class="stat__value">{{ formatNumber(data.feedback.handled) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">待处理</span>
                <strong class="stat__value">{{ formatNumber(data.feedback.unhandled) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">满意度</span>
                <strong class="stat__value">{{ satisfactionText }}</strong>
              </div>
            </div>

            <div class="section-title stats__sub">点踩原因分布</div>
            <DataState
              :empty="!reasonRows.length"
              empty-title="暂无点踩原因"
              empty-hint="没有用户提交带原因的负面反馈。"
              min-height="60px"
            >
              <div class="table-scroll">
                <el-table :data="reasonRows" border stripe size="default">
                  <el-table-column label="原因" min-width="160">
                    <template #default="{ row }">{{ row.label }}</template>
                  </el-table-column>
                  <el-table-column label="数量" width="120">
                    <template #default="{ row }">{{ formatNumber(row.count) }}</template>
                  </el-table-column>
                  <el-table-column label="占比" min-width="240">
                    <template #default="{ row }">
                      <div class="ratio">
                        <span class="ratio__track">
                          <span class="ratio__fill" :style="{ width: row.width }" />
                        </span>
                        <span class="ratio__text">{{ row.percent }}</span>
                      </div>
                    </template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>

        <!-- 会话 -->
        <section class="panel">
          <div class="panel__header">
            <h2>会话</h2>
            <span class="text-small text-secondary">历史会话与软删除情况</span>
          </div>
          <div class="panel__body">
            <div class="stats__metrics">
              <div class="stat">
                <span class="stat__label">会话总数</span>
                <strong class="stat__value">{{ formatNumber(data.conversations.total) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">有效会话</span>
                <strong class="stat__value">{{ formatNumber(data.conversations.active) }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">已删除</span>
                <strong class="stat__value">{{ formatNumber(data.conversations.deleted) }}</strong>
              </div>
            </div>
          </div>
        </section>

        <!-- 最近提问 -->
        <section class="panel">
          <div class="panel__header">
            <h2>最近提问</h2>
            <span class="text-small text-secondary">最新 {{ data.recent_questions.length }} 条</span>
          </div>
          <div class="panel__body">
            <DataState
              :empty="!data.recent_questions.length"
              empty-title="暂无提问记录"
              empty-hint="学生开始使用事务问答后，这里会显示最近的提问与回答状态。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="data.recent_questions" border stripe size="default">
                  <el-table-column label="时间" width="170">
                    <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
                  </el-table-column>
                  <el-table-column label="问题" min-width="300" show-overflow-tooltip>
                    <template #default="{ row }">{{ row.question }}</template>
                  </el-table-column>
                  <el-table-column label="领域" width="150">
                    <template #default="{ row }">{{ categoryLabel(row.category) }}</template>
                  </el-table-column>
                  <el-table-column label="回答状态" width="150">
                    <template #default="{ row }">
                      <StatusTag kind="answer" :code="row.answer_status" />
                    </template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>
      </div>
    </DataState>
  </div>
</template>

<style scoped lang="scss">
.stats__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.stats__metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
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

.stats__sub {
  margin-top: var(--space-lg);
}

.table-scroll {
  overflow-x: auto;
}

/** 表格内的比例条：细条 + 百分比文字 */
.ratio {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
}

.ratio__track {
  flex: 1;
  min-width: 60px;
  height: 6px;
  overflow: hidden;
  background: var(--c-info-bg);
  border-radius: 3px;
}

.ratio__fill {
  display: block;
  height: 6px;
  background: var(--c-primary);
  border-radius: 3px;
}

.ratio__text {
  flex: 0 0 52px;
  font-size: 12px;
  color: var(--c-text-secondary);
  text-align: right;
}

/** 分布区：两个分块并排，窄屏自动折行 */
.stats__dists {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: var(--space-lg) var(--space-xl);
}

.dist {
  display: flex;
  flex-direction: column;
}

.dist__head,
.dist__row {
  display: grid;
  grid-template-columns: minmax(88px, 1fr) 56px minmax(56px, 1fr) 48px;
  align-items: center;
  gap: var(--space-sm);
  padding: 7px 0;
}

.dist__head {
  font-size: 12px;
  color: var(--c-text-secondary);
  border-bottom: 1px solid var(--c-border);
}

.dist__row {
  font-size: 13px;
  border-bottom: 1px solid var(--c-border);

  &:last-child {
    border-bottom: none;
  }
}

.dist__num {
  text-align: right;
}

.dist__bar {
  height: 6px;
  overflow: hidden;
  background: var(--c-info-bg);
  border-radius: 3px;
}

.dist__bar-fill {
  display: block;
  height: 6px;
  background: var(--c-primary);
  border-radius: 3px;
}

.dist__percent {
  font-size: 12px;
  color: var(--c-text-secondary);
}

@media (max-width: 900px) {
  .stats__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .stats__dists {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
