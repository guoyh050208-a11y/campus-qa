<script setup lang="ts">
/**
 * 常用事务分类。
 *
 * 按业务归口列出全部分类与常见问题，点击问题直接进入问答工作台。
 * 分类下的「已收录资料数」来自后端真实统计（只算已生效资料），
 * 数字为 0 时明确提示「暂未收录」，而不是隐藏该分类。
 */
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { fetchKnowledgeOverview, type KnowledgeOverview } from '@/api/system'
import { AFFAIRS_CATEGORIES } from '@/config/affairs'

const router = useRouter()

const overview = ref<KnowledgeOverview | null>(null)
const loading = ref(true)
const error = ref('')
const keyword = ref('')
const activeKey = ref('')

const categories = computed(() => {
  const text = keyword.value.trim()
  if (!text) return AFFAIRS_CATEGORIES
  return AFFAIRS_CATEGORIES.filter(
    (item) =>
      item.title.includes(text) ||
      item.description.includes(text) ||
      item.department.includes(text) ||
      item.examples.some((example) => example.includes(text)),
  )
})

const visibleCategories = computed(() =>
  activeKey.value ? categories.value.filter((item) => item.key === activeKey.value) : categories.value,
)

async function load() {
  loading.value = true
  error.value = ''
  try {
    overview.value = await fetchKnowledgeOverview()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '资料统计加载失败'
  } finally {
    loading.value = false
  }
}

function countOf(code: string): number | null {
  if (!overview.value) return null
  return overview.value.categories.find((item) => item.code === code)?.documents ?? 0
}

function ask(question: string) {
  void router.push({ name: 'qa', query: { q: question } })
}

function reset() {
  keyword.value = ''
  activeKey.value = ''
}

onMounted(load)
</script>

<template>
  <div class="affairs">
    <header class="affairs__head">
      <div>
        <h1>常用事务分类</h1>
        <p>
          按业务归口划分的校园事务分类。点击任意问题可直接进入问答工作台，
          系统会依据对应分类下已生效的公开资料作答并标注来源。
        </p>
      </div>
      <el-button size="small" text :loading="loading" @click="load">刷新资料统计</el-button>
    </header>

    <!-- 筛选：关键词 + 分类切换 -->
    <section class="panel">
      <div class="filter-bar">
        <div class="filter-item">
          <label for="affairs-keyword">关键词</label>
          <el-input
            id="affairs-keyword"
            v-model="keyword"
            size="small"
            clearable
            placeholder="按分类名称、部门或问题内容筛选"
            style="width: 280px"
          />
        </div>
        <el-button size="small" @click="reset">重置</el-button>
        <span class="text-small text-secondary">
          当前显示 {{ visibleCategories.length }} / {{ AFFAIRS_CATEGORIES.length }} 个分类
        </span>
      </div>

      <div class="panel__body affairs__tabs" role="tablist" aria-label="事务分类筛选">
        <button
          type="button"
          class="affairs__tab"
          :class="{ 'is-active': activeKey === '' }"
          role="tab"
          :aria-selected="activeKey === ''"
          @click="activeKey = ''"
        >
          全部分类
        </button>
        <button
          v-for="item in AFFAIRS_CATEGORIES"
          :key="item.key"
          type="button"
          class="affairs__tab"
          :class="{ 'is-active': activeKey === item.key }"
          role="tab"
          :aria-selected="activeKey === item.key"
          @click="activeKey = item.key"
        >
          {{ item.title }}
        </button>
      </div>
    </section>

    <p v-if="error" class="affairs__error" role="alert">资料统计暂时无法获取：{{ error }}</p>

    <!-- 空状态：筛选无结果 -->
    <section v-if="!visibleCategories.length" class="panel">
      <div class="panel__body affairs__empty">
        <p class="affairs__empty-title">没有匹配的事务分类</p>
        <p class="text-small text-secondary">请更换关键词，或点击「重置」查看全部分类。</p>
        <el-button size="small" @click="reset">重置筛选</el-button>
      </div>
    </section>

    <section v-else class="affairs__list">
      <article v-for="category in visibleCategories" :key="category.key" class="panel affairs__item">
        <div class="panel__header">
          <h2>{{ category.title }}</h2>
          <span class="text-small text-secondary">归口部门：{{ category.department }}</span>
        </div>

        <div class="panel__body">
          <p class="affairs__desc">{{ category.description }}</p>

          <div class="affairs__meta">
            <span>
              已收录资料：
              <template v-if="loading">—</template>
              <template v-else-if="(countOf(category.key) ?? 0) === 0">
                <span class="placeholder">暂未收录</span>
              </template>
              <template v-else>{{ countOf(category.key) }} 份</template>
            </span>
            <span v-if="!loading && (countOf(category.key) ?? 0) === 0" class="affairs__hint">
              该分类下暂无生效资料，相关提问会如实告知「现有资料无法确认」。
            </span>
          </div>

          <h3 class="affairs__subtitle">常见问题</h3>
          <ul class="affairs__questions">
            <li v-for="example in category.examples" :key="example">
              <button type="button" class="affairs__question" @click="ask(example)">
                {{ example }}
              </button>
            </li>
          </ul>
        </div>
      </article>
    </section>

    <div class="disclaimer-bar">
      <strong>提示：</strong>
      <span>分类归属与资料数量由知识库实时统计，回答只依据已生效资料，请以学校最新正式通知为准。</span>
    </div>
  </div>
</template>

<style scoped lang="scss">
.affairs {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.affairs__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-lg);

  h1 {
    font-size: 19px;
  }

  p {
    max-width: 720px;
    margin: 4px 0 0;
    font-size: 13px;
    color: var(--c-text-secondary);
  }
}

.affairs__tabs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
}

.affairs__tab {
  padding: 5px 12px;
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
  }

  &.is-active {
    color: #fff;
    background: var(--c-primary);
    border-color: var(--c-primary);
  }
}

.affairs__error {
  margin: 0;
  font-size: 13px;
  color: var(--c-danger);
}

.affairs__empty {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}

.affairs__empty-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}

.affairs__list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: var(--space-lg);
}

.affairs__item {
  display: flex;
  flex-direction: column;
}

.affairs__item h2 {
  font-size: 15px;
}

.affairs__desc {
  margin: 0 0 10px;
  font-size: 13px;
  color: var(--c-text-secondary);
}

.affairs__meta {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding-bottom: 10px;
  font-size: 13px;
  border-bottom: 1px dashed var(--c-border);
}

.affairs__hint {
  font-size: 12px;
  color: var(--c-warning);
}

.affairs__subtitle {
  margin: var(--space-md) 0 var(--space-sm);
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-regular);
}

.affairs__questions {
  margin: 0;
  padding: 0;
  list-style: none;

  li + li {
    border-top: 1px dashed var(--c-border);
  }
}

.affairs__question {
  display: block;
  width: 100%;
  padding: 8px 0;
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

@media (max-width: 900px) {
  .affairs__head {
    flex-direction: column;
    gap: var(--space-sm);
  }

  .affairs__list {
    grid-template-columns: 1fr;
  }
}
</style>
