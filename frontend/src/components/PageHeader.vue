<script setup lang="ts">
/**
 * 页面标题区：标题 + 说明 + 右侧操作。
 * 统一各页面的标题层级与间距，避免每页各写一套。
 */
defineProps<{
  title: string
  description?: string
  /** 面包屑：不含当前页 */
  breadcrumb?: { label: string; to?: string }[]
}>()
</script>

<template>
  <header class="page-header">
    <nav v-if="breadcrumb?.length" class="page-header__crumb" aria-label="面包屑">
      <template v-for="(item, index) in breadcrumb" :key="item.label">
        <RouterLink v-if="item.to" :to="item.to">{{ item.label }}</RouterLink>
        <span v-else>{{ item.label }}</span>
        <span v-if="index < breadcrumb.length - 1" class="page-header__sep">/</span>
      </template>
    </nav>
    <div class="page-header__main">
      <div class="page-header__text">
        <h1>{{ title }}</h1>
        <p v-if="description">{{ description }}</p>
      </div>
      <div v-if="$slots.actions" class="page-header__actions">
        <slot name="actions" />
      </div>
    </div>
    <slot name="below" />
  </header>
</template>

<style scoped lang="scss">
.page-header {
  margin-bottom: var(--space-lg);
}

.page-header__crumb {
  display: flex;
  gap: 6px;
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--c-text-secondary);
}

.page-header__sep {
  color: var(--c-text-placeholder);
}

.page-header__main {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-lg);
  flex-wrap: wrap;
}

.page-header__text h1 {
  font-size: 19px;
  line-height: 1.4;
}

.page-header__text p {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--c-text-secondary);
}

.page-header__actions {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  flex-wrap: wrap;
}
</style>
