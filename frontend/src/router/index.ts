import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'

import { setUnauthorizedHandler } from '@/api/http'
import { useUserStore } from '@/stores/user'
import { hasToken } from '@/utils/token'

/**
 * 路由表。
 *
 * meta.requiresAuth：需要登录
 * meta.requiresAdmin：需要管理端身份（由后端 /auth/me/permissions 判定）
 * meta.permission：页面所需权限点，仅用于入口显隐（后端仍会逐个接口校验）
 *
 * 注意：前端守卫只负责界面跳转，**不构成权限边界**。
 * 任何管理端接口在后端都会重新校验角色与权限点。
 */
const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/auth/LoginView.vue'),
    meta: { title: '登录', layout: 'blank' },
  },
  {
    path: '/',
    component: () => import('@/layouts/PortalLayout.vue'),
    children: [
      {
        path: '',
        name: 'home',
        component: () => import('@/views/portal/HomeView.vue'),
        meta: { title: '服务首页' },
      },
      {
        path: 'affairs',
        name: 'affairs',
        component: () => import('@/views/portal/AffairsView.vue'),
        meta: { title: '常用事务分类' },
      },
      {
        path: 'qa',
        name: 'qa',
        component: () => import('@/views/portal/QaView.vue'),
        meta: { title: '事务问答', requiresAuth: true },
      },
      {
        path: 'conversations',
        name: 'conversations',
        component: () => import('@/views/portal/ConversationsView.vue'),
        meta: { title: '历史会话', requiresAuth: true },
      },
      {
        path: 'profile',
        name: 'profile',
        component: () => import('@/views/portal/ProfileView.vue'),
        meta: { title: '个人中心', requiresAuth: true },
      },
      {
        path: 'system-status',
        name: 'system-status',
        component: () => import('@/views/portal/SystemStatusView.vue'),
        meta: { title: '系统状态' },
      },
    ],
  },
  {
    path: '/admin',
    component: () => import('@/layouts/AdminLayout.vue'),
    meta: { requiresAuth: true, requiresAdmin: true },
    children: [
      {
        path: '',
        name: 'admin-home',
        component: () => import('@/views/admin/AdminHomeView.vue'),
        meta: { title: '管理概览', requiresAuth: true, requiresAdmin: true, permission: 'stats:read' },
      },
      {
        path: 'stats',
        name: 'admin-stats',
        component: () => import('@/views/admin/AdminStatsView.vue'),
        meta: {
          title: '检索与模型统计',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'stats:read',
        },
      },
      {
        path: 'users',
        name: 'admin-users',
        component: () => import('@/views/admin/AdminUsersView.vue'),
        meta: { title: '用户管理', requiresAuth: true, requiresAdmin: true, permission: 'user:read' },
      },
      {
        path: 'documents',
        name: 'admin-documents',
        component: () => import('@/views/admin/AdminDocumentsView.vue'),
        meta: {
          title: '知识文档',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'document:read',
        },
      },
      {
        path: 'catalog',
        name: 'admin-catalog',
        component: () => import('@/views/admin/AdminCatalogView.vue'),
        meta: {
          title: '分类与部门',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'document:read',
        },
      },
      {
        path: 'qa-records',
        name: 'admin-qa-records',
        component: () => import('@/views/admin/AdminQaRecordsView.vue'),
        meta: {
          title: '问答记录',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'qa:read_all',
        },
      },
      {
        path: 'feedback',
        name: 'admin-feedback',
        component: () => import('@/views/admin/AdminFeedbackView.vue'),
        meta: {
          title: '用户反馈',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'feedback:read',
        },
      },
      {
        path: 'audit-logs',
        name: 'admin-audit',
        component: () => import('@/views/admin/AdminAuditView.vue'),
        meta: {
          title: '审计日志',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'audit:read',
        },
      },
      {
        path: 'system',
        name: 'admin-system',
        component: () => import('@/views/admin/AdminSystemView.vue'),
        meta: {
          title: '系统参数',
          requiresAuth: true,
          requiresAdmin: true,
          permission: 'config:read',
        },
      },
    ],
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFoundView.vue'),
    meta: { title: '页面不存在', layout: 'blank' },
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior: () => ({ top: 0 }),
})

// 令牌失效时（刷新也失败）统一跳转登录页
setUnauthorizedHandler(() => {
  const current = router.currentRoute.value
  if (current.name !== 'login') {
    void router.replace({ name: 'login', query: { redirect: current.fullPath } })
  }
})

router.beforeEach(async (to) => {
  const userStore = useUserStore()
  const requiresAuth = Boolean(to.meta.requiresAuth)
  const requiresAdmin = Boolean(to.meta.requiresAdmin)

  // 已持有令牌但尚未加载用户信息（例如刷新页面）时先补齐
  if (!userStore.loaded && hasToken()) {
    await userStore.loadCurrentUser()
  }

  if (requiresAuth && !userStore.isAuthenticated) {
    return { name: 'login', query: { redirect: to.fullPath } }
  }

  if (requiresAdmin && !userStore.isAdmin) {
    // 不暴露管理端入口，也不给出具体权限信息
    return { name: 'home' }
  }

  // 已登录用户访问登录页时回到首页
  if (to.name === 'login' && userStore.isAuthenticated) {
    return { name: 'home' }
  }

  return true
})

router.afterEach((to) => {
  const base = import.meta.env.VITE_APP_TITLE || '面向校园事务的可溯源多智能体问答系统设计与实现'
  const title = to.meta?.title as string | undefined
  document.title = title ? `${title} - ${base}` : base
})

export default router
