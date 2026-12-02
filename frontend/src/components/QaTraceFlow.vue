<script setup lang="ts">
import { computed } from 'vue'

import type { Citation, TraceEvent } from '@/api/qa'

const props = defineProps<{
  events: TraceEvent[]
  citations?: Citation[]
}>()

interface TraceStep {
  key: string
  node_type: string
  agent: string
  status: TraceEvent['status']
  sequence: number
  elapsed_ms: number
  details: TraceEvent['details']
}

const NODE_LABELS: Record<string, string> = {
  understand: '理解问题',
  plan_route: '选择处理领域',
  route: '选择处理领域',
  retrieval: '检索校内资料',
  generate: '领域处理与生成',
  academic_agent: '教务 Agent',
  student_affairs_agent: '学生事务 Agent',
  campus_life_agent: '校园生活 Agent',
  aggregate: '汇总跨领域答复',
  verify_answer: '核验答案依据',
  skip_retrieval: '证据不足处理',
  finalize: '整理回答',
  answer: '最终回答',
  direct_llm: '直接大模型',
  rag: '检索增强回答',
}

const AGENT_LABELS: Record<string, string> = {
  academic: '教务',
  student_affairs: '学生事务',
  campus_life: '校园生活',
}

const DOMAIN_LABELS: Record<string, string> = {
  academic: '教务',
  student_affairs: '学生事务',
  campus_life: '校园生活',
  safety: '校园安全',
  notice: '通知公告',
  common: '通用规定',
}

const STATUS_LABELS: Record<TraceEvent['status'], string> = {
  started: '进行中',
  succeeded: '完成',
  skipped: '跳过',
  failed: '失败',
  degraded: '降级',
}

const citedByChunk = computed(() => {
  const map = new Map<number, Citation>()
  for (const citation of props.citations ?? []) map.set(citation.chunk_id, citation)
  return map
})

const citedChunkIds = computed(() => {
  const ids = new Set<number>((props.citations ?? []).filter((item) => item.cited).map((item) => item.chunk_id))
  for (const event of props.events) {
    if (event.node_type === 'answer') {
      for (const chunkId of event.details.citations ?? []) ids.add(chunkId)
    }
  }
  return ids
})

const steps = computed<TraceStep[]>(() => {
  const ordered = [...props.events].sort((a, b) => a.sequence - b.sequence)
  const result: TraceStep[] = []
  for (const event of ordered) {
    const agent = event.details.agent ?? ''
    if (event.status === 'started') {
      result.push({
        key: `${event.run_id}-${event.sequence}`,
        node_type: event.node_type,
        agent,
        status: event.status,
        sequence: event.sequence,
        elapsed_ms: 0,
        details: event.details,
      })
      continue
    }
    const open = [...result].reverse().find(
      (item) => item.node_type === event.node_type && item.agent === agent && item.status === 'started',
    )
    if (open) {
      open.status = event.status
      open.elapsed_ms = event.elapsed_ms
      open.details = { ...open.details, ...event.details }
    } else {
      result.push({
        key: `${event.run_id}-${event.sequence}`,
        node_type: event.node_type,
        agent,
        status: event.status,
        sequence: event.sequence,
        elapsed_ms: event.elapsed_ms,
        details: event.details,
      })
    }
  }
  return result
})

function sourceLabel(chunkId: number): string {
  const citation = citedByChunk.value.get(chunkId)
  if (citation?.cited) return `回答引用 [${citation.index}]`
  return citedChunkIds.value.has(chunkId) ? '回答已引用' : '检索命中'
}
</script>

<template>
  <div class="trace-flow">
    <p v-if="!steps.length" class="trace-flow__empty">正在等待真实执行事件…</p>
    <ol v-else class="trace-flow__list" aria-label="问答执行轨迹">
      <li v-for="step in steps" :key="step.key" class="trace-flow__item" :class="`is-${step.status}`">
        <span class="trace-flow__marker" aria-hidden="true" />
        <div class="trace-flow__card">
          <div class="trace-flow__head">
            <strong>{{ NODE_LABELS[step.node_type] ?? step.node_type }}</strong>
            <span v-if="step.agent" class="trace-flow__agent">{{ AGENT_LABELS[step.agent] ?? step.agent }}</span>
            <span class="trace-flow__status">{{ STATUS_LABELS[step.status] }}</span>
            <span v-if="step.status !== 'started'" class="trace-flow__time">{{ step.elapsed_ms }} ms</span>
          </div>

          <p v-if="step.details.domains?.length" class="trace-flow__line">
            识别领域：{{ step.details.domains.map((name) => DOMAIN_LABELS[name] ?? name).join('、') }}
          </p>
          <p v-if="step.details.selected_agents?.length" class="trace-flow__line">
            分派至 {{ step.details.selected_agents.map((name) => AGENT_LABELS[name] ?? name).join('、') }}
            <span v-if="step.details.fast_path"> · 单领域快速路径</span>
          </p>
          <p v-if="step.details.jev" class="trace-flow__line">
            Jev {{ step.details.jev.status === 'succeeded' ? '调用成功' : step.details.jev.status === 'skipped' ? '未实际调用' : '调用失败' }}
            · {{ step.details.jev.elapsed_ms }} ms
            <span v-if="step.details.jev.error"> · {{ step.details.jev.error }}</span>
          </p>
          <p v-if="step.details.input_summary" class="trace-flow__line">输入：{{ step.details.input_summary }}</p>
          <p v-if="step.details.output_summary" class="trace-flow__line">输出：{{ step.details.output_summary }}</p>
          <p v-if="step.details.evidence_supported !== undefined" class="trace-flow__line">
            证据核验：{{ step.details.evidence_supported === true ? '支持答案' : step.details.evidence_supported === false ? '证据不足或存在待确认项' : '未执行' }}
          </p>
          <p v-if="step.details.reason || step.details.error" class="trace-flow__line trace-flow__line--warning">
            {{ step.details.error || step.details.reason }}
          </p>

          <ul v-if="step.details.documents?.length" class="trace-flow__sources">
            <li v-for="source in step.details.documents" :key="source.chunk_id">
              <span class="trace-flow__source-title">{{ source.title }}</span>
              <span v-if="source.page_number"> · 第 {{ source.page_number }} 页</span>
              <span v-if="source.source_url" class="trace-flow__source-origin"> · {{ source.source_url }}</span>
              <span class="trace-flow__source-badge" :class="{ 'is-cited': citedChunkIds.has(source.chunk_id) }">
                {{ sourceLabel(source.chunk_id) }}
              </span>
              <p v-if="source.excerpt">{{ source.excerpt }}</p>
            </li>
          </ul>
        </div>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.trace-flow { font-size: 12px; color: var(--c-text-regular); }
.trace-flow__empty { margin: 0; color: var(--c-text-secondary); }
.trace-flow__list { margin: 0; padding: 0; list-style: none; }
.trace-flow__item { position: relative; padding: 0 0 13px 22px; border-left: 1px solid var(--c-border); margin-left: 6px; }
.trace-flow__item:last-child { border-left-color: transparent; padding-bottom: 0; }
.trace-flow__marker { position: absolute; top: 4px; left: -5px; width: 9px; height: 9px; border-radius: 50%; background: #8ca3b7; border: 2px solid #fff; box-shadow: 0 0 0 1px var(--c-border); }
.trace-flow__item.is-succeeded .trace-flow__marker { background: #2d7c62; }
.trace-flow__item.is-failed .trace-flow__marker { background: #b44a4a; }
.trace-flow__item.is-skipped .trace-flow__marker { background: #a7aeb5; }
.trace-flow__item.is-degraded .trace-flow__marker { background: #b18237; }
.trace-flow__item.is-started .trace-flow__marker { background: #356d9f; }
.trace-flow__card { border: 1px solid var(--c-border); border-radius: 6px; padding: 9px 11px; background: #fff; }
.trace-flow__head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.trace-flow__head strong { font-size: 12.5px; color: var(--c-text-primary); }
.trace-flow__agent, .trace-flow__time { color: var(--c-text-secondary); }
.trace-flow__status { margin-left: auto; color: #356d9f; }
.is-failed .trace-flow__status { color: #b44a4a; }
.is-skipped .trace-flow__status { color: #777; }
.trace-flow__line { margin: 6px 0 0; line-height: 1.55; overflow-wrap: anywhere; }
.trace-flow__line--warning { color: #a45336; }
.trace-flow__sources { margin: 7px 0 0; padding: 0; list-style: none; }
.trace-flow__sources li { margin-top: 5px; padding: 6px 8px; background: var(--c-bg-subtle); border-radius: 4px; line-height: 1.5; overflow-wrap: anywhere; }
.trace-flow__sources p { margin: 3px 0 0; color: var(--c-text-secondary); }
.trace-flow__source-title { font-weight: 600; }
.trace-flow__source-badge { margin-left: 6px; color: #6f7b84; }
.trace-flow__source-badge.is-cited { color: #2d7c62; }
</style>
