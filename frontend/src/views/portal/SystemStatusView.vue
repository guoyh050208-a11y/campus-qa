<script setup lang="ts">
import { onMounted, ref } from 'vue'

import { fetchHealth } from '@/api/system'
import { useAppStore } from '@/stores/app'
import type { HealthReport } from '@/types/api'

const appStore = useAppStore()

const report = ref<HealthReport | null>(null)
const loading = ref(false)
const error = ref('')

const STATUS_TEXT: Record<string, string> = {
  ok: '正常',
  degraded: '部分依赖异常',
  unhealthy: '不可用',
}

const COMPONENT_LABEL: Record<string, string> = {
  mysql: 'MySQL 8 关系数据库',
  redis: 'Redis 7 缓存与限流',
  milvus: 'Milvus 向量数据库',
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    report.value = await fetchHealth()
  } catch (err) {
    report.value = null
    error.value = err instanceof Error ? err.message : '健康检查失败'
  } finally {
    loading.value = false
  }
}

function tagType(status: string) {
  if (status === 'ok') return 'success'
  if (status === 'failed') return 'danger'
  return 'info'
}

onMounted(load)
</script>

<template>
  <div class="status">
    <section class="panel">
      <div class="panel__header">
        <h2>系统运行状态</h2>
        <el-button size="small" :loading="loading" @click="load">重新检测</el-button>
      </div>

      <div class="panel__body">
        <el-alert
          v-if="error"
          type="error"
          :closable="false"
          show-icon
          :title="error"
          description="请确认后端服务已在 127.0.0.1:8000 启动，或检查 Vite 代理配置。"
        />

        <template v-else-if="report">
          <div class="status__summary">
            <span class="text-secondary">整体状态</span>
            <el-tag :type="tagType(report.status === 'ok' ? 'ok' : report.status === 'degraded' ? 'skipped' : 'failed')">
              {{ STATUS_TEXT[report.status] ?? report.status }}
            </el-tag>
            <span class="mono text-secondary">
              {{ report.app }} v{{ report.version }} · {{ report.env }}
            </span>
          </div>

          <el-table :data="report.components" border stripe size="default">
            <el-table-column label="依赖组件" min-width="200">
              <template #default="{ row }">
                {{ COMPONENT_LABEL[row.name] ?? row.name }}
                <span class="mono text-secondary">（{{ row.name }}）</span>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="120">
              <template #default="{ row }">
                <el-tag v-if="row.status === 'ok'" type="success" effect="plain">正常</el-tag>
                <el-tag v-else-if="row.status === 'failed'" type="danger" effect="plain">异常</el-tag>
                <el-tag v-else type="info" effect="plain">未启用</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="检测耗时" width="120">
              <template #default="{ row }">{{ row.latency_ms }} ms</template>
            </el-table-column>
            <el-table-column label="说明" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono text-secondary">{{ row.detail || '-' }}</span>
              </template>
            </el-table-column>
          </el-table>
        </template>

        <el-skeleton v-else :rows="3" animated />
      </div>
    </section>

    <section class="panel">
      <div class="panel__header">
        <h2>当前配置概览</h2>
        <span class="text-small text-secondary">不包含任何密钥，仅用于联调自检</span>
      </div>
      <div class="panel__body">
        <el-descriptions v-if="appStore.meta" :column="2" border size="default">
          <el-descriptions-item label="大语言模型">
            {{ appStore.meta.llm_model }}
            <el-tag v-if="appStore.meta.llm_configured" size="small" type="success" effect="plain">
              已配置 Key
            </el-tag>
            <el-tag v-else size="small" type="warning" effect="plain">未配置 Key</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="向量化模型">
            {{ appStore.meta.embedding_model }}（{{ appStore.meta.embedding_device }}）
          </el-descriptions-item>
          <el-descriptions-item label="向量集合">
            <span class="mono">{{ appStore.meta.milvus_collection }}</span>
          </el-descriptions-item>
          <el-descriptions-item label="检索返回条数">
            Top-{{ appStore.meta.retrieval_final_top_k }}
          </el-descriptions-item>
          <el-descriptions-item label="智能体最大步数">
            {{ appStore.meta.agent_max_steps }}
          </el-descriptions-item>
          <el-descriptions-item label="向量 SDK">
            {{ appStore.meta.milvus_sdk_installed ? '已安装' : '未安装（阶段 4 启用）' }}
          </el-descriptions-item>
        </el-descriptions>
        <el-skeleton v-else :rows="3" animated />
      </div>
    </section>
  </div>
</template>

<style scoped lang="scss">
.status {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.status__summary {
  display: flex;
  align-items: center;
  gap: var(--space-md);
  margin-bottom: var(--space-md);
}
</style>
