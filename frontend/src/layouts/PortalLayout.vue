<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'

import { useAppStore } from '@/stores/app'
import { useUserStore } from '@/stores/user'

const route = useRoute()
const router = useRouter()
const appStore = useAppStore()
const userStore = useUserStore()

/** 小屏导航抽屉 */
const navOpen = ref(false)

onMounted(async () => {
  void appStore.loadMeta()
  // 已持有令牌时恢复登录态（刷新页面场景）
  if (!userStore.loaded) {
    await userStore.loadCurrentUser()
  }
})

// 路由变化时收起抽屉，避免遮住新页面
watch(
  () => route.fullPath,
  () => {
    navOpen.value = false
  },
)

/** 导航项：以校园服务门户的信息结构组织，而非产品功能罗列 */
const navItems = computed(() => {
  const items = [
    { name: 'home', label: '服务首页', to: '/' },
    { name: 'affairs', label: '常用事务', to: '/affairs' },
    { name: 'qa', label: '事务问答', to: '/qa' },
    { name: 'conversations', label: '历史会话', to: '/conversations' },
    { name: 'system-status', label: '系统状态', to: '/system-status' },
  ]
  // 管理端入口仅在具备管理端身份时展示；真实权限由后端校验
  if (userStore.isAdmin) {
    items.push({ name: 'admin-home', label: '管理后台', to: '/admin' })
  }
  return items
})

async function handleCommand(command: string) {
  if (command === 'profile') {
    await router.push({ name: 'profile' })
    return
  }
  if (command === 'admin') {
    await router.push({ name: 'admin-home' })
    return
  }
  if (command === 'conversations') {
    await router.push({ name: 'conversations' })
    return
  }
  if (command === 'logout') {
    await userStore.logout()
    ElMessage.success('已退出登录')
    if (route.meta.requiresAuth) {
      await router.replace({ name: 'login' })
    }
  }
}
</script>

<template>
  <div class="portal">
    <!-- 顶部：校名与服务名，稳重的深蓝底 -->
    <header class="portal__header">
      <div class="portal__header-inner">
        <button
          class="portal__menu-btn"
          type="button"
          aria-label="打开导航菜单"
          :aria-expanded="navOpen"
          @click="navOpen = !navOpen"
        >
          ☰
        </button>

        <div class="portal__brand">
          <span class="portal__brand-mark" aria-hidden="true">校</span>
          <div class="portal__brand-text">
            <strong>面向校园事务的可溯源多智能体问答系统设计与实现</strong>
            <span>教务处 · 学生工作处 · 后勤保障处 联合知识库</span>
          </div>
        </div>

        <nav class="portal__nav" :class="{ 'is-open': navOpen }" aria-label="主导航">
          <RouterLink
            v-for="item in navItems"
            :key="item.name"
            :to="item.to"
            class="portal__nav-link"
            active-class="is-active"
          >
            {{ item.label }}
          </RouterLink>
        </nav>

        <div class="portal__user">
          <span v-if="appStore.meta" class="portal__model mono">
            模型：{{ appStore.meta.llm_model }}
          </span>

          <template v-if="userStore.isAuthenticated">
            <el-dropdown trigger="click" @command="handleCommand">
              <span class="portal__user-trigger">
                {{ userStore.displayName }}
                <el-tag v-if="userStore.isAdmin" size="small" effect="dark" type="warning">
                  管理端
                </el-tag>
                <span class="portal__caret" aria-hidden="true">▾</span>
              </span>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item command="profile">个人中心</el-dropdown-item>
                  <el-dropdown-item command="conversations">历史会话</el-dropdown-item>
                  <el-dropdown-item v-if="userStore.isAdmin" command="admin" divided>
                    管理后台
                  </el-dropdown-item>
                  <el-dropdown-item command="logout" divided>退出登录</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
          <template v-else>
            <el-button size="small" type="primary" @click="router.push({ name: 'login' })">
              登录
            </el-button>
          </template>
        </div>
      </div>
    </header>

    <div
      v-if="navOpen"
      class="portal__mask"
      role="presentation"
      @click="navOpen = false"
    />

    <main class="portal__main">
      <RouterView />
    </main>

    <footer class="portal__footer">
      <div class="portal__footer-inner">
        <span>{{ appStore.disclaimer }}</span>
        <span v-if="appStore.meta" class="mono">
          v{{ appStore.meta.version }} · {{ appStore.meta.env }}
        </span>
      </div>
    </footer>
  </div>
</template>

<style scoped lang="scss">
.portal {
  display: flex;
  flex-direction: column;
  min-height: 100%;
}

.portal__header {
  background: var(--c-bg-header);
  border-bottom: 3px solid var(--c-primary);
}

.portal__header-inner {
  display: flex;
  align-items: center;
  gap: var(--space-xl);
  max-width: var(--layout-content-max);
  height: var(--layout-header-height);
  margin: 0 auto;
  padding: 0 var(--space-lg);
}

.portal__brand {
  display: flex;
  align-items: center;
  gap: 10px;
  color: #fff;
}

.portal__brand-mark {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  font-size: 17px;
  font-weight: 700;
  background: #ffffff;
  color: var(--c-primary-dark);
  border-radius: var(--radius-sm);
}

.portal__brand-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  max-width: 310px;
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

.portal__nav {
  display: flex;
  gap: 4px;
  margin-left: auto;
}

.portal__nav-link {
  padding: 6px 14px;
  font-size: 14px;
  color: #d5e2f2;
  border-radius: var(--radius-base);
  text-decoration: none;

  &:hover {
    background: rgba(255, 255, 255, 0.1);
    color: #fff;
    text-decoration: none;
  }

  &.is-active {
    background: rgba(255, 255, 255, 0.16);
    color: #fff;
    font-weight: 600;
  }
}

.portal__user {
  display: flex;
  align-items: center;
  gap: var(--space-md);
}

.portal__model {
  color: #b9cbe2;
}

.portal__user-trigger {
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

  &:hover {
    background: rgba(255, 255, 255, 0.2);
  }
}

.portal__caret {
  font-size: 11px;
  color: #cfdcec;
}

.portal__main {
  flex: 1;
  width: 100%;
  max-width: var(--layout-content-max);
  margin: 0 auto;
  padding: var(--space-lg);
}

.portal__footer {
  border-top: 1px solid var(--c-border);
  background: var(--c-bg-panel);
}

.portal__menu-btn {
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

.portal__mask {
  display: none;
}

.portal__footer-inner {
  display: flex;
  justify-content: space-between;
  gap: var(--space-lg);
  max-width: var(--layout-content-max);
  margin: 0 auto;
  padding: 10px var(--space-lg);
  font-size: 12px;
  color: var(--c-text-secondary);
}

@media (max-width: 900px) {
  .portal__header-inner {
    gap: var(--space-sm);
    padding: 0 var(--space-md);
  }

  .portal__menu-btn {
    display: inline-grid;
    place-items: center;
  }

  .portal__brand-text span {
    display: none;
  }

  .portal__brand-text {
    max-width: min(310px, 42vw);
  }

  .portal__model {
    display: none;
  }

  .portal__nav {
    position: fixed;
    top: var(--layout-header-height);
    right: 0;
    left: 0;
    z-index: 30;
    flex-direction: column;
    gap: 0;
    margin: 0;
    padding: var(--space-sm) 0;
    background: var(--c-bg-panel);
    border-bottom: 1px solid var(--c-border);
    box-shadow: var(--shadow-float);
    display: none;

    &.is-open {
      display: flex;
    }
  }

  .portal__nav-link {
    padding: 11px var(--space-lg);
    color: var(--c-text-regular);
    border-radius: 0;

    &:hover {
      background: var(--c-bg-subtle);
      color: var(--c-text-primary);
    }

    &.is-active {
      color: var(--c-primary-dark);
      background: var(--c-primary-light);
      font-weight: 600;
    }
  }

  .portal__mask {
    display: block;
    position: fixed;
    inset: var(--layout-header-height) 0 0 0;
    z-index: 20;
    background: rgba(23, 43, 77, 0.32);
  }

  .portal__main {
    padding: var(--space-md);
  }

  .portal__footer-inner {
    flex-direction: column;
    gap: 4px;
    padding: var(--space-md);
  }
}
</style>
