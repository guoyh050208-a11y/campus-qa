<script setup lang="ts">
/**
 * 数据状态容器：统一「加载中 / 加载失败 / 空数据 / 无权限 / 正常」五种状态。
 *
 * 约定：
 * - `error` 优先级最高，其次 `forbidden`，再次 `loading`，最后 `empty`；
 * - 失败与无权限状态都提供「重试 / 返回」出口，不留死胡同；
 * - 空状态给出具体原因与下一步动作，而不是只画一个图标。
 */
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    loading?: boolean
    error?: string
    /** 无权限：与「加载失败」区分，提示语气不同 */
    forbidden?: boolean
    empty?: boolean
    emptyTitle?: string
    emptyHint?: string
    /** 骨架行数；为 0 时不显示骨架 */
    skeletonRows?: number
    minHeight?: string
  }>(),
  {
    loading: false,
    error: '',
    forbidden: false,
    empty: false,
    emptyTitle: '暂无数据',
    emptyHint: '',
    skeletonRows: 4,
    minHeight: '160px',
  },
)

const emit = defineEmits<{ retry: [] }>()

const state = computed(() => {
  if (props.error) return 'error'
  if (props.forbidden) return 'forbidden'
  if (props.loading) return 'loading'
  if (props.empty) return 'empty'
  return 'ready'
})
</script>

<template>
  <div class="data-state" :style="{ minHeight }">
    <template v-if="state === 'loading'">
      <div v-if="skeletonRows > 0" class="data-state__skeleton" role="status" aria-live="polite">
        <span class="visually-hidden">正在加载</span>
        <div v-for="row in skeletonRows" :key="row" class="data-state__row" />
      </div>
      <p v-else class="data-state__text">正在加载…</p>
    </template>

    <div v-else-if="state === 'error'" class="data-state__block" role="alert">
      <p class="data-state__title">加载失败</p>
      <p class="data-state__text">{{ error }}</p>
      <el-button size="small" @click="emit('retry')">重新加载</el-button>
    </div>

    <div v-else-if="state === 'forbidden'" class="data-state__block" role="alert">
      <p class="data-state__title">没有访问权限</p>
      <p class="data-state__text">
        当前账号没有查看此页面的权限。如需使用，请联系系统管理员开通对应权限点。
      </p>
      <el-button size="small" @click="emit('retry')">重新检查</el-button>
    </div>

    <div v-else-if="state === 'empty'" class="data-state__block">
      <p class="data-state__title">{{ emptyTitle }}</p>
      <p v-if="emptyHint" class="data-state__text">{{ emptyHint }}</p>
      <slot name="empty-action" />
    </div>

    <slot v-else />
  </div>
</template>

<style scoped lang="scss">
.data-state {
  display: flex;
  flex-direction: column;
  justify-content: center;
}

.data-state__skeleton {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: var(--space-sm) 0;
}

.data-state__row {
  height: 14px;
  border-radius: var(--radius-sm);
  background: var(--c-info-bg);
  animation: data-state-pulse 1.2s ease-in-out infinite;
}

.data-state__row:nth-child(odd) {
  width: 82%;
}

@keyframes data-state-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.55;
  }
}

@media (prefers-reduced-motion: reduce) {
  .data-state__row {
    animation: none;
  }
}

.data-state__block {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  padding: var(--space-lg);
  border: 1px dashed var(--c-border-strong);
  border-radius: var(--radius-base);
  background: var(--c-bg-subtle);
}

.data-state__title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--c-text-primary);
}

.data-state__text {
  margin: 0 0 4px;
  font-size: 13px;
  color: var(--c-text-secondary);
  line-height: 1.6;
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
