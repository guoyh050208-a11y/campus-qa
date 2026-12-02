<script setup lang="ts">
/**
 * 校园服务首页。
 *
 * 设计定位：校园门户的「服务入口页」，先给办事入口与分类导航，
 * 再给资料收录范围。所有数字来自后端 `/meta/knowledge`（只统计已生效资料），
 * 不做任何美化性虚构。
 */
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { fetchKnowledgeOverview, type KnowledgeOverview } from '@/api/system'
import { AFFAIRS_CATEGORIES, CROSS_DEPARTMENT_QUESTIONS, HANDBOOK_QUESTIONS } from '@/config/affairs'
import { useUserStore } from '@/stores/user'

const router = useRouter()
const userStore = useUserStore()

const overview = ref<KnowledgeOverview | null>(null)
const loading = ref(true)
const error = ref('')

/** 常见事务快捷入口：均为校内真实高频事项 */
const QUICK_ENTRIES: { label: string; question: string }[] = [
  { label: '转专业次数', question: HANDBOOK_QUESTIONS.transferCount },
  { label: '转专业公示', question: HANDBOOK_QUESTIONS.transferNotice },
  { label: '奖学金年级要求', question: HANDBOOK_QUESTIONS.scholarshipYear },
  { label: '宿舍关门时间', question: HANDBOOK_QUESTIONS.dormHours },
  { label: '必修课重修', question: HANDBOOK_QUESTIONS.retake },
  { label: '图书借阅', question: HANDBOOK_QUESTIONS.library },
  { label: '消防检查', question: HANDBOOK_QUESTIONS.fireInspection },
  { label: '留级规定', question: HANDBOOK_QUESTIONS.academicStanding },
  { label: '重修与奖学金', question: CROSS_DEPARTMENT_QUESTIONS.retakeScholarship },
  { label: '转专业与宿舍', question: CROSS_DEPARTMENT_QUESTIONS.transferDorm },
]

function ask(question: string) {
  void router.push({ name: 'qa', query: { q: question } })
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    overview.value = await fetchKnowledgeOverview()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '资料概览加载失败'
  } finally {
    loading.value = false
  }
}

/** 分类 → 已收录资料数 */
function countOf(code: string): number | null {
  if (!overview.value) return null
  const hit = overview.value.categories.find((item) => item.code === code)
  return hit ? hit.documents : 0
}

onMounted(load)
</script>

<template>
  <div class="home">
    <!-- 通知条：校园门户常见的信息提示位 -->
    <div class="home__notice">
      <span class="home__notice-tag">服务说明</span>
      <span>
        本系统依据校内已审核公开的规章制度、办事指南与通知公告提供咨询，
        涉及个人成绩、处分、资助资格与审批结果时，请以对应部门的正式答复为准。
        所有回答均标注来源，<strong>请以学校最新正式通知为准</strong>。
      </span>
    </div>

    <!-- 资料收录情况：真实数字，加载失败时明确说明而不是显示 0 -->
    <section class="panel">
      <div class="panel__header">
        <h2>资料收录情况</h2>
        <el-button size="small" text :loading="loading" @click="load">刷新</el-button>
      </div>
      <div class="panel__body">
        <p v-if="error" class="home__overview-error" role="alert">
          资料概览暂时无法获取：{{ error }}
        </p>
        <div v-else class="metric-grid">
          <div class="metric">
            <div class="metric__label">可检索资料</div>
            <div class="metric__value">
              <template v-if="loading">—</template>
              <template v-else>{{ overview?.documents ?? 0 }}<span class="metric__unit">份</span></template>
            </div>
            <div class="metric__note">已审核生效，草稿与停用资料不参与回答</div>
          </div>
          <div class="metric">
            <div class="metric__label">知识片段</div>
            <div class="metric__value">
              <template v-if="loading">—</template>
              <template v-else>{{ overview?.chunks ?? 0 }}<span class="metric__unit">条</span></template>
            </div>
            <div class="metric__note">回答引用的最小单位</div>
          </div>
          <div class="metric">
            <div class="metric__label">归口部门</div>
            <div class="metric__value">
              <template v-if="loading">—</template>
              <template v-else>{{ overview?.departments.length ?? 0 }}<span class="metric__unit">个</span></template>
            </div>
            <div class="metric__note">资料标注的发布部门数量</div>
          </div>
          <div class="metric">
            <div class="metric__label">事务分类</div>
            <div class="metric__value">
              <template v-if="loading">—</template>
              <template v-else>{{ overview?.categories.length ?? 0 }}<span class="metric__unit">类</span></template>
            </div>
            <div class="metric__note">按业务归口划分</div>
          </div>
        </div>
      </div>
    </section>

    <!-- 快捷入口：常见事务办理 -->
    <section class="panel">
      <div class="panel__header">
        <h2>常用事务</h2>
        <span class="text-small text-secondary">点击直接提问</span>
      </div>
      <div class="panel__body home__entry-body">
        <button
          v-for="entry in QUICK_ENTRIES"
          :key="entry.label"
          class="home__entry-btn"
          type="button"
          @click="ask(entry.question)"
        >
          {{ entry.label }}
        </button>
      </div>
    </section>

    <!-- 事务分类：信息型列表布局 -->
    <section class="home__categories">
      <article v-for="category in AFFAIRS_CATEGORIES" :key="category.key" class="panel category">
        <div class="panel__header category__header">
          <h2>{{ category.title }}</h2>
          <el-tag size="small" type="info" effect="plain">{{ category.department }}</el-tag>
        </div>

        <div class="category__desc">
          {{ category.description }}
          <span class="category__count">
            已收录
            <template v-if="loading">—</template>
            <template v-else>{{ countOf(category.key) ?? 0 }}</template>
            份资料
          </span>
        </div>

        <ul class="category__list">
          <li v-for="example in category.examples" :key="example">
            <button type="button" class="category__link" @click="ask(example)">
              {{ example }}
            </button>
          </li>
        </ul>

        <div class="panel__footer category__footer">
          <RouterLink class="category__more" :to="{ name: 'affairs' }">查看全部事务分类</RouterLink>
        </div>
      </article>
    </section>

    <!-- 未登录提示：明确说明登录后可用能力，而不是空白 -->
    <div v-if="!userStore.isAuthenticated" class="home__guest">
      <div>
        <strong>登录后可发起提问并保存历史会话</strong>
        <p>未登录状态下可以浏览服务说明与资料收录情况。</p>
      </div>
      <el-button type="primary" size="small" @click="router.push({ name: 'login' })">
        立即登录
      </el-button>
    </div>

    <div class="disclaimer-bar">
      <strong>提示：</strong>
      <span>回答内容会标注资料来源、发布部门与页码，请以学校最新正式通知为准。</span>
    </div>
  </div>
</template>

<style scoped lang="scss">
.home {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.home__notice {
  display: flex;
  align-items: baseline;
  gap: var(--space-sm);
  padding: 9px var(--space-md);
  font-size: 13px;
  color: var(--c-text-regular);
  background: var(--c-primary-light);
  border: 1px solid var(--c-primary-border);
  border-radius: var(--radius-base);
}

.home__notice-tag {
  flex: none;
  padding: 1px 6px;
  font-size: 12px;
  font-weight: 600;
  color: #fff;
  background: var(--c-primary);
  border-radius: var(--radius-sm);
}

.home__overview-error {
  margin: 0;
  font-size: 13px;
  color: var(--c-danger);
}

.home__entry-body {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
}

.home__entry-btn {
  padding: 6px 14px;
  font-size: 13px;
  font-family: inherit;
  color: var(--c-text-regular);
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
  cursor: pointer;

  &:hover {
    color: var(--c-primary);
    border-color: var(--c-primary-border);
    background: var(--c-primary-light);
  }
}

.home__categories {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: var(--space-lg);
}

.category {
  display: flex;
  flex-direction: column;
}

.category__header h2 {
  font-size: 15px;
}

.category__desc {
  padding: 10px var(--space-lg);
  font-size: 13px;
  color: var(--c-text-secondary);
  border-bottom: 1px dashed var(--c-border);
}

.category__count {
  display: block;
  margin-top: 2px;
  color: var(--c-text-placeholder);
}

.category__list {
  flex: 1;
  margin: 0;
  padding: var(--space-sm) var(--space-lg) var(--space-md);
  list-style: none;

  li {
    position: relative;
    padding: 5px 0 5px 14px;

    &::before {
      content: '';
      position: absolute;
      top: 13px;
      left: 2px;
      width: 4px;
      height: 4px;
      background: var(--c-primary-border);
      border-radius: 50%;
    }
  }
}

.category__link {
  padding: 0;
  font-size: 13.5px;
  font-family: inherit;
  color: var(--c-text-regular);
  text-align: left;
  background: none;
  border: none;
  cursor: pointer;

  &:hover {
    color: var(--c-primary);
    text-decoration: underline;
  }
}

.category__footer {
  text-align: right;
}

.category__more {
  font-size: 13px;
}

.home__guest {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-lg);
  padding: var(--space-lg);
  background: var(--c-bg-panel);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-md);

  strong {
    font-size: 14px;
  }

  p {
    margin: 2px 0 0;
    font-size: 13px;
    color: var(--c-text-secondary);
  }
}

@media (max-width: 900px) {
  .home__categories {
    grid-template-columns: 1fr;
  }

  .home__guest {
    flex-direction: column;
    align-items: flex-start;
    gap: var(--space-sm);
  }
}
</style>
