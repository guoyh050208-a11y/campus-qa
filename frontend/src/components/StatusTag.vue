<script setup lang="ts">
/**
 * 状态标签：把后端枚举码统一映射成中文与配色。
 * 同一语义在所有页面使用同一种颜色，避免各页自定配色。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    /** 状态码（后端枚举） */
    code: string
    /** 字典类型，决定用哪套映射 */
    kind?:
      | 'effective'
      | 'index'
      | 'answer'
      | 'evidence'
      | 'risk'
      | 'rating'
      | 'handled'
      | 'verify'
      | 'component'
      | 'task'
    /** 覆盖显示文本 */
    label?: string
  }>(),
  { kind: 'effective' },
)

type Tone = 'neutral' | 'info' | 'success' | 'warning' | 'danger'

const DICTS: Record<string, Record<string, { label: string; tone: Tone }>> = {
  effective: {
    draft: { label: '草稿', tone: 'neutral' },
    effective: { label: '生效中', tone: 'success' },
    superseded: { label: '已被替代', tone: 'warning' },
    expired: { label: '已过期', tone: 'warning' },
    disabled: { label: '已停用', tone: 'neutral' },
  },
  index: {
    pending: { label: '待索引', tone: 'neutral' },
    parsing: { label: '解析中', tone: 'info' },
    chunking: { label: '分块中', tone: 'info' },
    embedding: { label: '向量化中', tone: 'info' },
    indexed: { label: '已索引', tone: 'success' },
    failed: { label: '索引失败', tone: 'danger' },
  },
  answer: {
    answered: { label: '已回答', tone: 'success' },
    refused: { label: '证据不足拒答', tone: 'warning' },
    failed: { label: '生成失败', tone: 'danger' },
  },
  evidence: {
    sufficient: { label: '证据充分', tone: 'success' },
    partial: { label: '证据部分', tone: 'warning' },
    insufficient: { label: '证据不足', tone: 'danger' },
  },
  risk: {
    low: { label: '低风险', tone: 'neutral' },
    medium: { label: '中风险', tone: 'warning' },
    high: { label: '高风险', tone: 'danger' },
  },
  rating: {
    like: { label: '有帮助', tone: 'success' },
    dislike: { label: '待改进', tone: 'danger' },
  },
  handled: {
    true: { label: '已处理', tone: 'success' },
    false: { label: '待处理', tone: 'warning' },
  },
  verify: {
    true: { label: '核验通过', tone: 'success' },
    false: { label: '核验有疑点', tone: 'warning' },
    unknown: { label: '未核验', tone: 'neutral' },
  },
  component: {
    ok: { label: '正常', tone: 'success' },
    skipped: { label: '未启用', tone: 'neutral' },
    failed: { label: '异常', tone: 'danger' },
  },
  task: {
    pending: { label: '排队中', tone: 'neutral' },
    running: { label: '执行中', tone: 'info' },
    succeeded: { label: '已完成', tone: 'success' },
    degraded: { label: '已降级', tone: 'warning' },
    skipped: { label: '已跳过', tone: 'neutral' },
    failed: { label: '失败', tone: 'danger' },
  },
}

const entry = computed(() => {
  const dict = DICTS[props.kind] ?? {}
  return dict[props.code] ?? { label: props.code || '未知', tone: 'neutral' as Tone }
})
</script>

<template>
  <span class="status-tag" :class="`status-tag--${entry.tone}`">
    {{ label ?? entry.label }}
  </span>
</template>

<style scoped lang="scss">
.status-tag {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  font-size: 12px;
  line-height: 1;
  white-space: nowrap;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
}

.status-tag--neutral {
  color: var(--c-text-regular);
  background: var(--c-info-bg);
  border-color: var(--c-border);
}

.status-tag--info {
  color: var(--c-primary-dark);
  background: var(--c-primary-light);
  border-color: var(--c-primary-border);
}

.status-tag--success {
  color: var(--c-success);
  background: var(--c-success-bg);
  border-color: #cbe6d7;
}

.status-tag--warning {
  color: var(--c-warning);
  background: var(--c-warning-bg);
  border-color: #f0dcb8;
}

.status-tag--danger {
  color: var(--c-danger);
  background: var(--c-danger-bg);
  border-color: #f0d3d0;
}
</style>
