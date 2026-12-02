<script setup lang="ts">
/**
 * 管理端布局：左侧导航 + 右侧内容。
 *
 * 设计定位：与教务管理系统一致的信息型后台，导航为分区列表，
 * 不使用图标卡片墙或彩色渐变，选中态用左侧色条 + 浅底表示。
 *
 * 权限：导航项按后端下发的权限点过滤，但**这不是权限边界**，
 * 每个管理端接口都会在后端重新校验。
 */
import { computed, ref } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'

import { ADMIN_NAV } from '@/api/adminConsole'
import { useUserStore } from '@/stores/user'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

/** 小屏下侧栏是否展开 */
const drawerOpen = ref(false)

const visibleNav = computed(() => {
  if (userStore.profile?.is_superuser) return ADMIN_NAV
  return ADMIN_NAV.filter((item) => userStore.can(item.permission))
})

const currentTitle = computed(() => {
  const matched = ADMIN_NAV.find((item) => route.name === item.name)
  return matched?.title ?? '管理后台'
})

function closeDrawer() {
  drawerOpen.value = false
}

function goPortal() {
  void router.push({ name: 'home' })
}

function goProfile() {
  void router.push({ name: 'profile' })
}

async function logout() {
  await userStore.logout()
  await router.replace({ name: 'login' })
}
</script>

<template>
  <div class="admin">
    <header class="admin__topbar">
      <button
        class="admin__menu-btn"
        type="button"
        aria-label="打开导航菜单"
        :aria-expanded="drawerOpen"
        @click="drawerOpen = !drawerOpen"
      >
        ☰
      </button>
      <div class="admin__brand">
        <span class="admin__brand-mark" aria-hidden="true">校</span>
        <div class="admin__brand-text">
          <strong>面向校园事务的可溯源多智能体问答系统设计与实现 · 管理后台</strong>
          <span>{{ currentTitle }}</span>
        </div>
      </div>
      <div class="admin__topbar-right">
        <el-button size="small" text @click="goPortal">返回服务门户</el-button>
        <el-dropdown trigger="click">
          <span class="admin__user">
            {{ userStore.displayName }}
            <span aria-hidden="true">▾</span>
          </span>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item @click="goProfile">个人中心</el-dropdown-item>
              <el-dropdown-item divided @click="logout">退出登录</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </header>

    <div class="admin__body">
      <aside class="admin__side" :class="{ 'is-open': drawerOpen }" aria-label="管理端导航">
        <nav>
          <RouterLink
            v-for="item in visibleNav"
            :key="item.name"
            :to="item.path"
            class="admin__nav-item"
            active-class="is-active"
            @click="closeDrawer"
          >
            <span class="admin__nav-title">{{ item.title }}</span>
            <span class="admin__nav-desc">{{ item.description }}</span>
          </RouterLink>
        </nav>
        <p v-if="!visibleNav.length" class="admin__nav-empty">
          当前账号没有可访问的管理功能。
        </p>
      </aside>

      <div
        v-if="drawerOpen"
        class="admin__mask"
        role="presentation"
        @click="closeDrawer"
      />

      <main class="admin__content">
        <RouterView />
      </main>
    </div>
  </div>
</template>

<style scoped lang="scss">
.admin {
  display: flex;
  flex-direction: column;
  min-height: 100%;
}

.admin__topbar {
  display: flex;
  align-items: center;
  gap: var(--space-md);
  height: var(--layout-header-height);
  padding: 0 var(--space-lg);
  background: var(--c-bg-header);
  border-bottom: 3px solid var(--c-primary);
}

.admin__menu-btn {
  display: none;
  width: 32px;
  height: 32px;
  font-size: 16px;
  color: #fff;
  background: rgba(255, 255, 255, 0.12);
  border: none;
  border-radius: var(--radius-base);
  cursor: pointer;
}

.admin__brand {
  display: flex;
  align-items: center;
  gap: 10px;
  color: #fff;
}

.admin__brand-mark {
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  font-weight: 700;
  color: var(--c-primary-dark);
  background: #fff;
  border-radius: var(--radius-sm);
}

.admin__brand-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 370px;
  line-height: 1.25;

  strong {
    font-size: 13px;
    line-height: 1.3;
    overflow-wrap: anywhere;
  }

  span {
    font-size: 11.5px;
    color: #b9cbe2;
  }
}

.admin__topbar-right {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  margin-left: auto;

  :deep(.el-button) {
    color: #d5e2f2;
  }
}

.admin__user {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  font-size: 14px;
  color: #fff;
  background: rgba(255, 255, 255, 0.12);
  border-radius: var(--radius-base);
  cursor: pointer;
  outline: none;
}

.admin__body {
  display: flex;
  flex: 1;
  min-height: 0;
}

.admin__side {
  flex: 0 0 216px;
  padding: var(--space-md) 0;
  background: var(--c-bg-panel);
  border-right: 1px solid var(--c-border);
  overflow-y: auto;
}

.admin__nav-item {
  display: block;
  padding: 9px var(--space-lg);
  color: var(--c-text-regular);
  text-decoration: none;
  border-left: 3px solid transparent;

  &:hover {
    background: var(--c-bg-subtle);
    text-decoration: none;
  }

  &.is-active {
    color: var(--c-primary-dark);
    background: var(--c-primary-light);
    border-left-color: var(--c-primary);

    .admin__nav-title {
      font-weight: 600;
    }
  }
}

.admin__nav-title {
  display: block;
  font-size: 14px;
}

.admin__nav-desc {
  display: block;
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--c-text-secondary);
}

.admin__nav-empty {
  padding: 0 var(--space-lg);
  font-size: 13px;
  color: var(--c-text-secondary);
}

.admin__content {
  flex: 1;
  min-width: 0;
  padding: var(--space-lg);
}

.admin__mask {
  display: none;
}

@media (max-width: 900px) {
  .admin__menu-btn {
    display: inline-grid;
    place-items: center;
  }

  .admin__brand-text span {
    display: none;
  }

  .admin__brand-text {
    max-width: min(370px, 50vw);
  }

  .admin__side {
    position: fixed;
    top: var(--layout-header-height);
    bottom: 0;
    left: 0;
    z-index: 30;
    width: 240px;
    transform: translateX(-100%);
    transition: transform 0.16s ease-out;
    box-shadow: var(--shadow-float);
  }

  .admin__side.is-open {
    transform: translateX(0);
  }

  .admin__mask {
    display: block;
    position: fixed;
    inset: var(--layout-header-height) 0 0 0;
    z-index: 20;
    background: rgba(23, 43, 77, 0.32);
  }

  .admin__content {
    padding: var(--space-md);
  }
}

@media (prefers-reduced-motion: reduce) {
  .admin__side {
    transition: none;
  }
}
</style>
