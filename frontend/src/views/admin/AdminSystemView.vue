<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import { fetchSystemConfig } from '@/api/adminConsole'
import type { ConfigItem, SystemConfigSnapshot } from '@/api/adminConsole'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import StatusTag from '@/components/StatusTag.vue'

/**
 * 系统参数（只读）。
 *
 * 页面上所有取值都来自后端运行配置（环境变量 / 设置），本页不提供在线修改入口：
 * 误改模型、检索或隐私参数会直接影响回答质量与合规要求，改配置需修改配置后重启服务。
 * 密钥只展示「是否已配置」，后端不会下发密钥内容。
 */

const EMPTY = '—'

const data = ref<SystemConfigSnapshot | null>(null)
const loading = ref(false)
const errorText = ref('')

/** 依赖组件名 → 中文 */
const COMPONENT_LABELS: Record<string, string> = {
  mysql: '数据库',
  redis: '缓存',
  milvus: '向量库',
  embedding: '向量模型',
  jev: '外部判定服务',
  poppler: 'PDF 解析回退引擎',
}

interface ConfigValueLine {
  /** 对象的子键名；非对象取值时为 null */
  key: string | null
  text: string
}

function componentLabel(name: string): string {
  return COMPONENT_LABELS[name] ?? name
}

/** 标量 → 文本；空串与空值统一显示「—」，不编造内容 */
function scalarText(value: unknown): string {
  if (value === null || value === undefined) return EMPTY
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number') return value.toLocaleString('zh-CN')
  const text = String(value).trim()
  return text ? text : EMPTY
}

/**
 * 对象子项 → 文本。
 * 解析引擎这类结构（含 available / version / path）给出「可用（版本）」，
 * 其余对象按键值对展开，避免整块 JSON 直接塞进页面。
 */
function objectEntryText(value: unknown): string {
  if (value === null || value === undefined) return EMPTY
  if (typeof value !== 'object') return scalarText(value)
  if (Array.isArray(value)) return itemText(value)

  const record = value as Record<string, unknown>
  if (typeof record.available === 'boolean') {
    const version = scalarText(record.version)
    const path = scalarText(record.path)
    return [
      record.available ? '可用' : '不可用',
      version === EMPTY ? '' : `（${version}）`,
      path === EMPTY ? '' : ` · ${path}`,
    ].join('')
  }

  const parts = Object.entries(record).map(([key, item]) => `${key}: ${itemText(item)}`)
  return parts.length ? parts.join('；') : EMPTY
}

/** 任意取值 → 文本（数组用顿号连接） */
function itemText(value: unknown): string {
  if (Array.isArray(value)) {
    return value.length ? value.map((item) => itemText(item)).join('、') : EMPTY
  }
  if (value !== null && typeof value === 'object') return objectEntryText(value)
  return scalarText(value)
}

/** 配置项 → 展示行；对象逐子键成行，其余取值单行 */
function configValueLines(item: ConfigItem): ConfigValueLine[] {
  const value = item.value
  if (Array.isArray(value)) {
    return [{ key: null, text: itemText(value) }]
  }
  if (value !== null && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>)
    if (!entries.length) return [{ key: null, text: EMPTY }]
    return entries.map(([key, sub]) => ({ key, text: objectEntryText(sub) }))
  }
  return [{ key: null, text: scalarText(value) }]
}

/** 毫秒：不足 1 秒按 ms，达到 1 秒按 s */
function formatMs(value: number | null | undefined): string {
  if (value === null || value === undefined) return EMPTY
  if (value >= 1000) return `${(value / 1000).toFixed(1)} s`
  return `${Number.isInteger(value) ? value.toLocaleString('zh-CN') : value.toFixed(1)} ms`
}

const configuredSecrets = computed(() => (data.value?.secrets ?? []).filter((item) => item.configured).length)

async function load() {
  loading.value = true
  errorText.value = ''
  try {
    data.value = await fetchSystemConfig()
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
  <div class="system">
    <PageHeader
      title="系统参数"
      description="本页参数来自后端配置（环境变量 / 设置），修改需改配置后重启服务；界面不提供直接改写，避免误操作。"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <DataState
      :loading="loading"
      :error="errorText"
      :empty="!data"
      empty-title="暂无系统参数"
      empty-hint="后端未返回运行配置，请确认服务已启动且当前账号具备 config:read 权限。"
      @retry="load"
    >
      <div v-if="data" class="system__body">
        <!-- 运行信息 -->
        <section class="panel">
          <div class="panel__header">
            <h2>运行信息</h2>
            <span class="text-small text-secondary">来自后端 /admin/system/config</span>
          </div>
          <div class="panel__body">
            <div class="system__metrics">
              <div class="stat">
                <span class="stat__label">运行环境</span>
                <strong class="stat__value stat__value--text">{{ data.app_env || EMPTY }}</strong>
              </div>
              <div class="stat">
                <span class="stat__label">系统版本</span>
                <strong class="stat__value stat__value--text">{{ data.app_version || EMPTY }}</strong>
              </div>
            </div>
          </div>
        </section>

        <!-- 依赖组件状态 -->
        <section class="panel">
          <div class="panel__header">
            <h2>依赖组件状态</h2>
            <span class="text-small text-secondary">进入页面时检测一次，可点右上角刷新重新检测</span>
          </div>
          <div class="panel__body">
            <DataState
              :empty="!data.components.length"
              empty-title="未获取到组件状态"
              empty-hint="后端健康检查未返回组件状态，请确认数据库、缓存等依赖服务是否已启动。"
              min-height="72px"
            >
              <div class="table-scroll">
                <el-table :data="data.components" border stripe size="default">
                  <el-table-column label="组件" min-width="220">
                    <template #default="{ row }">
                      <span>{{ componentLabel(row.name) }}</span>
                      <span v-if="COMPONENT_LABELS[row.name]" class="mono text-secondary">
                        （{{ row.name }}）
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="状态" width="110">
                    <template #default="{ row }">
                      <StatusTag kind="component" :code="row.status" />
                    </template>
                  </el-table-column>
                  <el-table-column label="说明" min-width="280" show-overflow-tooltip>
                    <template #default="{ row }">{{ row.detail || EMPTY }}</template>
                  </el-table-column>
                  <el-table-column label="耗时" width="110">
                    <template #default="{ row }">{{ formatMs(row.latency_ms) }}</template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>

        <!-- 密钥状态 -->
        <section class="panel">
          <div class="panel__header">
            <h2>密钥状态</h2>
            <span class="text-small text-secondary">
              已配置 {{ configuredSecrets }} / {{ data.secrets.length }}
            </span>
          </div>
          <div class="panel__body">
            <p class="system__hint text-small text-secondary">
              出于安全考虑，本页只显示密钥是否已配置，不显示密钥内容。
            </p>
            <DataState
              :empty="!data.secrets.length"
              empty-title="没有需要配置的密钥"
              min-height="60px"
            >
              <div class="table-scroll">
                <el-table :data="data.secrets" border stripe size="default">
                  <el-table-column label="密钥" min-width="220">
                    <template #default="{ row }">
                      <div>{{ row.label }}</div>
                      <div class="mono text-secondary">{{ row.key }}</div>
                    </template>
                  </el-table-column>
                  <el-table-column label="状态" width="120">
                    <template #default="{ row }">
                      <el-tag
                        :type="row.configured ? 'success' : 'warning'"
                        effect="plain"
                        size="small"
                      >
                        {{ row.configured ? '已配置' : '未配置' }}
                      </el-tag>
                    </template>
                  </el-table-column>
                </el-table>
              </div>
            </DataState>
          </div>
        </section>

        <!-- 配置分组 -->
        <DataState
          :empty="!data.groups.length"
          empty-title="暂无配置分组"
          empty-hint="后端未下发任何配置分组。"
          min-height="72px"
        >
          <div class="system__groups">
            <section v-for="group in data.groups" :key="group.group" class="panel">
              <div class="panel__header">
                <h2>{{ group.label }}</h2>
                <span class="mono text-secondary">{{ group.group }}</span>
              </div>
              <div class="panel__body">
                <DataState
                  :empty="!group.items.length"
                  empty-title="该分组暂无参数"
                  min-height="60px"
                >
                  <el-descriptions :column="1" border size="default">
                    <el-descriptions-item v-for="item in group.items" :key="item.key">
                      <template #label>
                        <span class="config__label">{{ item.label }}</span>
                        <span class="mono text-secondary config__key">{{ item.key }}</span>
                      </template>
                      <div
                        v-for="line in configValueLines(item)"
                        :key="line.key ?? 'value'"
                        class="config__line"
                      >
                        <span v-if="line.key" class="mono config__sub-key">{{ line.key }}：</span>
                        <span>{{ line.text }}</span>
                      </div>
                      <div v-if="item.note" class="text-small text-secondary config__note">
                        {{ item.note }}
                      </div>
                    </el-descriptions-item>
                  </el-descriptions>
                </DataState>
              </div>
            </section>
          </div>
        </DataState>
      </div>
    </DataState>
  </div>
</template>

<style scoped lang="scss">
.system__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.system__metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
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

  &--text {
    font-size: 15px;
  }
}

.system__hint {
  margin: 0 0 var(--space-md);
}

.system__groups {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.table-scroll {
  overflow-x: auto;
}

/** 配置项：中文名与配置键分两行展示，便于对照环境变量 */
.config__label {
  display: block;
}

.config__key {
  display: block;
}

.config__line {
  font-size: 13px;
}

.config__sub-key {
  color: var(--c-text-secondary);
}

.config__note {
  margin-top: 2px;
}

@media (max-width: 900px) {
  .system__metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
