<script setup lang="ts">
/**
 * 管理概览。
 *
 * 全部指标来自后端真实聚合（`/admin/stats/overview`、`/admin/users/stats`、`/admin/roles`），
 * 不使用任何示例数字；接口失败时明确显示失败原因，而不是显示 0。
 */
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'

import { fetchRoles, fetchUserStatistics } from '@/api/admin'
import { ADMIN_NAV, fetchStatsOverview, type StatsOverview } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import StatusTag from '@/components/StatusTag.vue'
import { useUserStore } from '@/stores/user'
import type { RoleDetail, UserStatistics } from '@/types/api'

const userStore = useUserStore()

const overview = ref<StatsOverview | null>(null)
const users = ref<UserStatistics | null>(null)
const roles = ref<RoleDetail[]>([])
const loading = ref(true)
const error = ref('')

const AGENT_LABELS: Record<string, string> = {
  academic: '教务智能体',
  student_affairs: '学生事务智能体',
  campus_life: '校园生活智能体',
}

const CATEGORY_LABELS: Record<string, string> = {
  academic: '教务与学籍',
  student_affairs: '奖助与评优',
  campus_life: '宿舍与后勤',
  notice: '通知与办事指南',
  safety: '安全与防范',
  common: '学生通用制度',
}

const ROLE_SOURCE_LABELS: Record<string, string> = {
  llm: '模型路由',
  rule: '规则路由',
  jev: 'Jev 判定',
  hybrid: '混合路由',
  fallback: '兜底路由',
  unknown: '未记录',
}

const visibleNav = () => {
  if (userStore.profile?.is_superuser) return ADMIN_NAV
  return ADMIN_NAV.filter((item) => userStore.can(item.permission))
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [stats, userStats, roleList] = await Promise.all([
      fetchStatsOverview(),
      fetchUserStatistics().catch(() => null),
      fetchRoles().catch(() => []),
    ])
    overview.value = stats
    users.value = userStats
    roles.value = roleList
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : '概览数据加载失败'
    overview.value = null
  } finally {
    loading.value = false
  }
}

function formatMs(value: number): string {
  if (!value) return '—'
  return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${Math.round(value)} ms`
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

function share(count: number, total: number): number {
  if (!total) return 0
  return Math.round((count / total) * 1000) / 10
}

onMounted(load)
</script>

<template>
  <div class="admin-home">
    <PageHeader
      title="管理概览"
      description="知识库、问答与反馈的运行概况。所有数字由后端实时聚合，点击左侧导航进入各管理功能。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
        <RouterLink :to="{ name: 'admin-documents' }">
          <el-button size="small" type="primary">上传资料</el-button>
        </RouterLink>
      </template>
    </PageHeader>

    <DataState :loading="loading" :error="error" min-height="220px" @retry="load">
      <template v-if="overview">
        <!-- 关键指标 -->
        <section class="panel">
          <div class="panel__header">
            <h2>关键指标</h2>
            <span class="text-small text-secondary">
              统计时间 {{ formatTime(overview.generated_at) }}
            </span>
          </div>
          <div class="panel__body">
            <div class="metric-grid">
              <div class="metric">
                <div class="metric__label">知识文档</div>
                <div class="metric__value">{{ overview.knowledge.documents }}</div>
                <div class="metric__note">
                  生效中 {{ overview.knowledge.effective_documents }} · 已索引
                  {{ overview.knowledge.indexed_documents }}
                </div>
              </div>
              <div class="metric">
                <div class="metric__label">知识片段</div>
                <div class="metric__value">{{ overview.knowledge.chunks }}</div>
                <div class="metric__note">
                  索引失败 {{ overview.knowledge.failed_documents }} 份文档
                </div>
              </div>
              <div class="metric">
                <div class="metric__label">累计问答</div>
                <div class="metric__value">{{ overview.qa.total }}</div>
                <div class="metric__note">
                  近 24 小时 {{ overview.qa.last_24h }} · 近 7 天 {{ overview.qa.last_7d }}
                </div>
              </div>
              <div class="metric">
                <div class="metric__label">平均回答耗时</div>
                <div class="metric__value">
                  {{ formatMs(overview.qa.avg_total_ms) }}
                </div>
                <div class="metric__note">P95 {{ formatMs(overview.qa.p95_total_ms) }}</div>
              </div>
              <div class="metric">
                <div class="metric__label">模型调用</div>
                <div class="metric__value">{{ overview.qa.llm_calls }}</div>
                <div class="metric__note">检索 {{ overview.retrieval.queries }} 次</div>
              </div>
              <div class="metric">
                <div class="metric__label">反馈满意度</div>
                <div class="metric__value">
                  {{ (overview.feedback.satisfaction_rate * 100).toFixed(1) }}
                  <span class="metric__unit">%</span>
                </div>
                <div class="metric__note">
                  共 {{ overview.feedback.total }} 条 · 待处理 {{ overview.feedback.unhandled }}
                </div>
              </div>
              <div class="metric">
                <div class="metric__label">账号总数</div>
                <div class="metric__value">{{ users?.total ?? '—' }}</div>
                <div class="metric__note">
                  <template v-if="users">
                    正常 {{ users.active }} · 禁用 {{ users.disabled }} · 锁定 {{ users.locked }}
                  </template>
                  <template v-else>无权限查看用户统计</template>
                </div>
              </div>
              <div class="metric">
                <div class="metric__label">会话数</div>
                <div class="metric__value">{{ overview.conversations.total }}</div>
                <div class="metric__note">
                  有效 {{ overview.conversations.active }} · 已删除
                  {{ overview.conversations.deleted }}
                </div>
              </div>
            </div>
          </div>
        </section>

        <div class="admin-home__cols">
          <!-- 待办：需要管理员跟进的事情 -->
          <section class="panel">
            <div class="panel__header">
              <h2>待跟进事项</h2>
            </div>
            <div class="panel__body">
              <ul class="todo-list">
                <li>
                  <span>知识文档索引失败</span>
                  <strong :class="{ 'is-warn': overview.knowledge.failed_documents > 0 }">
                    {{ overview.knowledge.failed_documents }}
                  </strong>
                </li>
                <li>
                  <span>待处理用户反馈</span>
                  <strong :class="{ 'is-warn': overview.feedback.unhandled > 0 }">
                    {{ overview.feedback.unhandled }}
                  </strong>
                </li>
                <li>
                  <span>核验有疑点的回答</span>
                  <strong :class="{ 'is-warn': overview.verification.failed > 0 }">
                    {{ overview.verification.failed }}
                  </strong>
                </li>
                <li>
                  <span>拒答（证据不足）</span>
                  <strong>{{ overview.qa.refused }}</strong>
                </li>
                <li>
                  <span>生成失败</span>
                  <strong :class="{ 'is-warn': overview.qa.failed > 0 }">
                    {{ overview.qa.failed }}
                  </strong>
                </li>
              </ul>
              <p class="text-small text-secondary admin-home__todo-note">
                上述指标偏低说明知识库覆盖不足。可在「知识文档」补充资料，
                或先在「问答记录」中查看拒答与失败的具体问题。
              </p>
            </div>
          </section>

          <!-- 路由与智能体 -->
          <section class="panel">
            <div class="panel__header">
              <h2>智能体处理量</h2>
            </div>
            <div class="panel__body">
              <p v-if="!overview.agents.length" class="text-small text-secondary">
                暂无智能体执行记录。
              </p>
              <div v-for="item in overview.agents" :key="item.agent" class="agent-row">
                <div class="agent-row__head">
                  <span>{{ AGENT_LABELS[item.agent] ?? item.agent }}</span>
                  <span class="text-small text-secondary">
                    {{ item.runs }} 次 · 平均 {{ formatMs(item.avg_total_ms) }} ·
                    {{ item.avg_steps }} 步
                  </span>
                </div>
                <div class="ratio-bar">
                  <div class="ratio-bar__track">
                    <div class="ratio-bar__fill" :style="{ width: `${share(item.runs, overview.qa.total)}%` }" />
                  </div>
                  <span class="ratio-bar__value">
                    {{ share(item.runs, overview.qa.total).toFixed(1) }}%
                  </span>
                </div>
              </div>

              <h3 class="admin-home__sub">路由来源</h3>
              <p v-if="!overview.route_sources.length" class="text-small text-secondary">
                暂无路由记录。
              </p>
              <ul v-else class="source-list">
                <li v-for="item in overview.route_sources" :key="item.code">
                  <span>{{ ROLE_SOURCE_LABELS[item.code] ?? item.code }}</span>
                  <span class="text-secondary">{{ item.count }} 次</span>
                </li>
              </ul>
            </div>
          </section>
        </div>

        <div class="admin-home__cols">
          <!-- 最近提问 -->
          <section class="panel">
            <div class="panel__header">
              <h2>最近提问</h2>
              <RouterLink :to="{ name: 'admin-qa-records' }" class="text-small">
                查看全部
              </RouterLink>
            </div>
            <div class="panel__body">
              <p v-if="!overview.recent_questions.length" class="text-small text-secondary">
                暂无问答记录。
              </p>
              <ul v-else class="recent-list">
                <li v-for="item in overview.recent_questions" :key="item.id">
                  <div class="recent-list__question">{{ item.question }}</div>
                  <div class="recent-list__meta">
                    <span>{{ CATEGORY_LABELS[item.category] ?? (item.category || '未分类') }}</span>
                    <StatusTag :code="item.answer_status" kind="answer" />
                    <span>{{ formatTime(item.created_at) }}</span>
                  </div>
                </li>
              </ul>
            </div>
          </section>

          <!-- 分类分布 -->
          <section class="panel">
            <div class="panel__header">
              <h2>问答领域分布</h2>
            </div>
            <div class="panel__body">
              <p v-if="!overview.categories.length" class="text-small text-secondary">
                暂无问答记录。
              </p>
              <div v-for="item in overview.categories" :key="item.code" class="agent-row">
                <div class="agent-row__head">
                  <span>{{ CATEGORY_LABELS[item.code] ?? item.code }}</span>
                  <span class="text-small text-secondary">{{ item.count }} 次</span>
                </div>
                <div class="ratio-bar">
                  <div class="ratio-bar__track">
                    <div class="ratio-bar__fill" :style="{ width: `${share(item.count, overview.qa.total)}%` }" />
                  </div>
                  <span class="ratio-bar__value">
                    {{ share(item.count, overview.qa.total).toFixed(1) }}%
                  </span>
                </div>
              </div>
            </div>
          </section>
        </div>

        <!-- 我的权限 -->
        <section class="panel">
          <div class="panel__header">
            <h2>当前身份与权限</h2>
            <span class="text-small text-secondary">权限以后端下发为准</span>
          </div>
          <div class="panel__body">
            <dl class="kv-list">
              <dt>登录名</dt>
              <dd>{{ userStore.profile?.username ?? '—' }}</dd>
              <dt>角色</dt>
              <dd>{{ userStore.roleNames.join('、') || '—' }}</dd>
              <dt>超级管理员</dt>
              <dd>{{ userStore.profile?.is_superuser ? '是' : '否' }}</dd>
              <dt>权限点数量</dt>
              <dd>{{ userStore.permissions.length }}</dd>
              <dt>可访问菜单</dt>
              <dd>{{ visibleNav().map((item) => item.title).join('、') || '—' }}</dd>
            </dl>
            <p v-if="roles.length" class="text-small text-secondary admin-home__todo-note">
              系统内置角色：{{ roles.map((item) => `${item.name}（${item.permissions.length} 个权限点）`).join('；') }}
            </p>
          </div>
        </section>
      </template>
    </DataState>
  </div>
</template>

<style scoped lang="scss">
.admin-home {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.admin-home__cols {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: var(--space-lg);
  margin-top: var(--space-lg);
}

.admin-home__sub {
  margin: var(--space-lg) 0 var(--space-sm);
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-regular);
}

.admin-home__todo-note {
  margin: var(--space-md) 0 0;
  line-height: 1.6;
}

.todo-list {
  margin: 0;
  padding: 0;
  list-style: none;

  li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 7px 0;
    font-size: 13.5px;
    border-bottom: 1px dashed var(--c-border);

    &:last-child {
      border-bottom: none;
    }
  }

  strong {
    font-size: 15px;
    font-variant-numeric: tabular-nums;

    &.is-warn {
      color: var(--c-warning);
    }
  }
}

.agent-row {
  margin-bottom: var(--space-md);
}

.agent-row__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-sm);
  margin-bottom: 4px;
  font-size: 13.5px;
}

.source-list {
  margin: 0;
  padding: 0;
  list-style: none;

  li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 5px 0;
    font-size: 13px;
    border-bottom: 1px dashed var(--c-border);

    &:last-child {
      border-bottom: none;
    }
  }
}

.recent-list {
  margin: 0;
  padding: 0;
  list-style: none;

  li {
    padding: 8px 0;
    border-bottom: 1px dashed var(--c-border);

    &:last-child {
      border-bottom: none;
    }
  }
}

.recent-list__question {
  font-size: 13.5px;
  line-height: 1.5;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.recent-list__meta {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  margin-top: 4px;
  font-size: 12px;
  color: var(--c-text-secondary);
}
</style>
