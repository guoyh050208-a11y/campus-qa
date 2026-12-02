<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { fetchCatalog } from '@/api/adminConsole'
import type { CatalogSnapshot } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import StatusTag from '@/components/StatusTag.vue'

/**
 * 分类与部门。
 *
 * 分类是系统预置的 6 个知识分类，部门取自文档元数据中的归口部门；
 * 本页只用于查看归属与分布，不提供分类的新增、改名或删除，
 * 所有数字均来自后端对真实文档的聚合（/admin/catalog），不含占位值。
 */

const EMPTY = '—'

const data = ref<CatalogSnapshot | null>(null)
const loading = ref(false)
const errorText = ref('')

/** 千分位整数 */
function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined) return EMPTY
  return value.toLocaleString('zh-CN')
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

/** 分类分布：生效占比 = 生效中 / 文档总数 */
const categoryRows = computed(() =>
  (data.value?.categories ?? []).map((item) => ({
    code: item.code,
    label: item.label || item.code,
    total: item.total,
    active: item.active,
    inactive: item.inactive,
    width: barWidth(item.active, item.total),
    percent: formatPercent(item.active, item.total),
  })),
)

/** 部门分布：未填写归口部门的文档由后端归入「未标注」 */
const departmentRows = computed(() =>
  (data.value?.departments ?? []).map((item) => ({
    name: item.name || '未标注',
    total: item.total,
    active: item.active,
    inactive: item.inactive,
    width: barWidth(item.active, item.total),
    percent: formatPercent(item.active, item.total),
  })),
)

async function load() {
  loading.value = true
  errorText.value = ''
  try {
    data.value = await fetchCatalog()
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
  <div class="catalog">
    <PageHeader
      title="分类与部门"
      description="分类由系统预置（6 个知识分类），部门为文档元数据中的归口部门；本页用于查看归属与分布，分类本身不可在此新增或删除。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <DataState
      :loading="loading"
      :error="errorText"
      :empty="!data"
      empty-title="暂无分类与部门数据"
      empty-hint="后端未返回目录数据，请确认服务已启动且当前账号具备 document:read 权限。"
      @retry="load"
    >
      <div v-if="data" class="catalog__body">
        <!-- 分类 -->
        <section class="panel">
          <div class="panel__header">
            <h2>知识分类</h2>
            <span class="text-small text-secondary">共 {{ categoryRows.length }} 个分类</span>
          </div>
          <div class="panel__body">
            <DataState
              :empty="!categoryRows.length"
              empty-title="暂无分类"
              empty-hint="后端未返回任何分类，请检查知识分类配置。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="categoryRows" border stripe size="default">
                  <el-table-column label="分类" min-width="160">
                    <template #default="{ row }">{{ row.label }}</template>
                  </el-table-column>
                  <el-table-column label="编码" width="140">
                    <template #default="{ row }">
                      <span class="mono">{{ row.code }}</span>
                    </template>
                  </el-table-column>
                  <el-table-column label="文档总数" width="110">
                    <template #default="{ row }">{{ formatNumber(row.total) }}</template>
                  </el-table-column>
                  <el-table-column label="生效中" width="100">
                    <template #default="{ row }">{{ formatNumber(row.active) }}</template>
                  </el-table-column>
                  <el-table-column label="未生效" width="100">
                    <template #default="{ row }">{{ formatNumber(row.inactive) }}</template>
                  </el-table-column>
                  <el-table-column label="生效占比" min-width="220">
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
          <div class="panel__footer text-small text-secondary">
            common 为三个智能体共享的检索分类，safety 归校园生活智能体检索；分类由系统预置，
            本页不提供新增或删除。
          </div>
        </section>

        <!-- 部门 -->
        <section class="panel">
          <div class="panel__header">
            <h2>归口部门</h2>
            <span class="text-small text-secondary">共 {{ departmentRows.length }} 个部门</span>
          </div>
          <div class="panel__body">
            <DataState
              :empty="!departmentRows.length"
              empty-title="暂无部门数据"
              empty-hint="还没有文档填写归口部门，上传文档时填写后即可在这里看到分布。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="departmentRows" border stripe size="default">
                  <el-table-column label="部门" min-width="180">
                    <template #default="{ row }">{{ row.name }}</template>
                  </el-table-column>
                  <el-table-column label="文档总数" width="110">
                    <template #default="{ row }">{{ formatNumber(row.total) }}</template>
                  </el-table-column>
                  <el-table-column label="生效中" width="100">
                    <template #default="{ row }">{{ formatNumber(row.active) }}</template>
                  </el-table-column>
                  <el-table-column label="未生效" width="100">
                    <template #default="{ row }">{{ formatNumber(row.inactive) }}</template>
                  </el-table-column>
                  <el-table-column label="生效占比" min-width="220">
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
          <div class="panel__footer text-small text-secondary">
            部门取自文档元数据中的「归口部门」字段，未填写的文档统一计入「未标注」。
          </div>
        </section>

        <!-- 状态字典 -->
        <div class="catalog__dicts">
          <section class="panel">
            <div class="panel__header">
              <h2>文档生效状态</h2>
              <span class="text-small text-secondary">按全部文档统计</span>
            </div>
            <div class="panel__body">
              <DataState
                :empty="!data.effective_statuses.length"
                empty-title="暂无文档记录"
                min-height="60px"
              >
                <div class="table-scroll">
                  <el-table :data="data.effective_statuses" border stripe size="default">
                    <el-table-column label="状态" min-width="140">
                      <template #default="{ row }">
                        <StatusTag kind="effective" :code="row.code" />
                      </template>
                    </el-table-column>
                    <el-table-column label="数量" width="110">
                      <template #default="{ row }">{{ formatNumber(row.count) }}</template>
                    </el-table-column>
                  </el-table>
                </div>
              </DataState>
            </div>
          </section>

          <section class="panel">
            <div class="panel__header">
              <h2>索引状态</h2>
              <span class="text-small text-secondary">按全部文档统计</span>
            </div>
            <div class="panel__body">
              <DataState
                :empty="!data.index_statuses.length"
                empty-title="暂无文档记录"
                min-height="60px"
              >
                <div class="table-scroll">
                  <el-table :data="data.index_statuses" border stripe size="default">
                    <el-table-column label="状态" min-width="140">
                      <template #default="{ row }">
                        <StatusTag kind="index" :code="row.code" />
                      </template>
                    </el-table-column>
                    <el-table-column label="数量" width="110">
                      <template #default="{ row }">{{ formatNumber(row.count) }}</template>
                    </el-table-column>
                  </el-table>
                </div>
              </DataState>
            </div>
          </section>
        </div>
      </div>
    </DataState>
  </div>
</template>

<style scoped lang="scss">
.catalog__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.catalog__dicts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: var(--space-lg);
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

@media (max-width: 900px) {
  .catalog__dicts {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
