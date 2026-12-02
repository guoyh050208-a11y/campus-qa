import { defineStore } from 'pinia'

import * as userApi from '@/api/user'
import type { RegisterPayload, UserProfile } from '@/types/api'
import { clearTokens, getRefreshToken, hasToken, setTokens } from '@/utils/token'

interface State {
  /** 当前登录用户，未登录为 null */
  profile: UserProfile | null
  /** 后端下发的权限点，前端仅用于控制入口显隐 */
  permissions: string[]
  /** 是否具备管理端身份（由后端判定） */
  isAdmin: boolean
  /** 是否已从后端加载过用户信息 */
  loaded: boolean
  loading: boolean
}

/**
 * 用户仓库。
 *
 * 安全约定：角色与权限**一律以后端返回为准**。前端不会因为本地存储被篡改
 * 而获得任何真实权限——所有管理端接口在后端都会重新校验角色与权限点。
 * 这里的判断只影响界面入口是否展示。
 */
export const useUserStore = defineStore('user', {
  state: (): State => ({
    profile: null,
    permissions: [],
    isAdmin: false,
    loaded: false,
    loading: false,
  }),

  getters: {
    /** 是否已登录 */
    isAuthenticated: (state): boolean => Boolean(state.profile) && hasToken(),
    /** 展示名：优先姓名，其次登录名 */
    displayName: (state): string =>
      state.profile?.real_name || state.profile?.username || '未登录',
    /** 角色名称列表，用于界面展示 */
    roleNames: (state): string[] => (state.profile?.roles ?? []).map((item) => item.name),
    /** 是否拥有某权限点 */
    can: (state) => {
      return (code: string): boolean =>
        state.profile?.is_superuser === true || state.permissions.includes(code)
    },
  },

  actions: {
    /** 登录：保存令牌并写入用户信息 */
    async login(username: string, password: string): Promise<void> {
      const result = await userApi.login(username, password)
      setTokens(result.token.access_token, result.token.refresh_token)
      this.profile = result.user
      this.permissions = result.permissions
      this.loaded = true
      await this.refreshAdminFlag()
    },

    /** 注册（注册后不自动登录，需用户手动登录） */
    async register(payload: RegisterPayload): Promise<UserProfile> {
      return userApi.register(payload)
    },

    /**
     * 加载当前用户。
     * 页面刷新后调用；失败时清空登录态，避免界面出现「半登录」状态。
     */
    async loadCurrentUser(): Promise<void> {
      if (!hasToken()) {
        this.reset()
        return
      }
      this.loading = true
      try {
        const [profile, permissionInfo] = await Promise.all([
          userApi.fetchCurrentUser(),
          userApi.fetchMyPermissions(),
        ])
        this.profile = profile
        this.permissions = permissionInfo.permissions
        this.isAdmin = permissionInfo.is_admin
        this.loaded = true
      } catch {
        clearTokens()
        this.reset()
      } finally {
        this.loading = false
      }
    },

    /** 从后端刷新权限信息（管理员改过角色后调用） */
    async refreshAdminFlag(): Promise<void> {
      try {
        const info = await userApi.fetchMyPermissions()
        this.permissions = info.permissions
        this.isAdmin = info.is_admin
      } catch {
        this.isAdmin = false
      }
    },

    /** 更新资料后同步本地状态 */
    setProfile(profile: UserProfile): void {
      this.profile = profile
    },

    /** 退出登录：先通知后端撤销会话，再清理本地状态 */
    async logout(): Promise<void> {
      const refreshToken = getRefreshToken()
      try {
        if (refreshToken) {
          await userApi.logout(refreshToken)
        }
      } catch {
        // 后端不可用时也必须清理本地登录态
      } finally {
        clearTokens()
        this.reset()
      }
    },

    /** 仅清理本地状态（令牌已被拦截器清理时使用） */
    reset(): void {
      this.profile = null
      this.permissions = []
      this.isAdmin = false
      this.loaded = false
    },
  },
})

/** 供非组件环境（如路由守卫）复用的类型 */
export type UserStore = ReturnType<typeof useUserStore>
