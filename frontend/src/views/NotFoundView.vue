<script setup lang="ts">
import { useRouter } from 'vue-router'

const router = useRouter()
</script>

<template>
  <div class="not-found">
    <div class="not-found__box panel">
      <div class="panel__body">
        <h1>页面不存在</h1>
        <p class="text-secondary">您访问的页面可能已调整或地址输入有误。</p>
        <el-button type="primary" @click="router.push('/')">返回服务首页</el-button>
      </div>
    </div>
  </div>
</template>

<style scoped lang="scss">
.not-found {
  display: grid;
  place-items: center;
  min-height: 100vh;
  padding: var(--space-lg);
  background: var(--c-bg-page);
}

.not-found__box {
  width: 100%;
  max-width: 460px;
  text-align: center;

  h1 {
    margin-bottom: var(--space-sm);
    font-size: 19px;
  }

  p {
    margin: 0 0 var(--space-lg);
    font-size: 13.5px;
  }
}
</style>
