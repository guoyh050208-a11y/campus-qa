<script setup lang="ts">
/**
 * 分页条：统一分页控件的外观与文案。
 * 只在总数为 0 时隐藏，其余情况都保留（含只有一页），便于用户确认总数。
 */
const props = withDefaults(
  defineProps<{
    page: number
    pageSize: number
    total: number
    pageSizes?: number[]
    disabled?: boolean
  }>(),
  { pageSizes: () => [10, 20, 50], disabled: false },
)

const emit = defineEmits<{
  'update:page': [value: number]
  'update:pageSize': [value: number]
}>()
</script>

<template>
  <div v-if="total > 0" class="pagination-bar">
    <span class="pagination-bar__total">共 {{ total }} 条</span>
    <el-pagination
      :current-page="props.page"
      :page-size="props.pageSize"
      :page-sizes="props.pageSizes"
      :total="props.total"
      :disabled="props.disabled"
      layout="sizes, prev, pager, next, jumper"
      background
      @update:current-page="emit('update:page', $event)"
      @update:page-size="emit('update:pageSize', $event)"
    />
  </div>
</template>

<style scoped lang="scss">
.pagination-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-md);
  flex-wrap: wrap;
  padding: var(--space-md) var(--space-lg);
  border-top: 1px solid var(--c-border);
  background: var(--c-bg-subtle);
}

.pagination-bar__total {
  font-size: 12px;
  color: var(--c-text-secondary);
}
</style>
