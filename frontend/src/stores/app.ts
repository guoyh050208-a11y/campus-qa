import { defineStore } from 'pinia'

import { fetchSystemMeta } from '@/api/system'
import type { SystemMeta } from '@/types/api'

interface State {
  meta: SystemMeta | null
  loading: boolean
  error: string
}

/**
 * 系统信息仓库：应用启动时拉取一次，用于展示模型名、免责声明与联调自检。
 */
export const useAppStore = defineStore('app', {
  state: (): State => ({
    meta: null,
    loading: false,
    error: '',
  }),
  getters: {
    /** 统一免责声明，所有问答相关界面固定展示 */
    disclaimer: (state): string =>
      state.meta?.disclaimer ||
      '本系统回答仅依据校内已审核公开资料生成，不替代学校作出决定，请以学校最新正式通知为准。',
    /** 后端是否已配置模型 API Key */
    llmConfigured: (state): boolean => state.meta?.llm_configured ?? false,
  },
  actions: {
    async loadMeta(force = false): Promise<void> {
      if (this.meta && !force) return
      this.loading = true
      this.error = ''
      try {
        this.meta = await fetchSystemMeta()
      } catch (err) {
        this.error = err instanceof Error ? err.message : '系统信息加载失败'
      } finally {
        this.loading = false
      }
    },
  },
})
