/**
 * Axios 实例与统一错误处理。
 *
 * 约定：后端所有接口返回 ApiResponse 结构。
 * - code === 0 视为成功，拦截器直接返回 data 字段；
 * - code !== 0 或 HTTP 非 2xx 时抛出 ApiError，业务层只需 try/catch 一种异常；
 * - 访问令牌过期（401）时自动用刷新令牌换取新令牌并重放一次原请求，
 *   刷新失败则清理令牌并跳转登录页。
 */

import axios, {
  AxiosError,
  type AxiosInstance,
  type AxiosRequestConfig,
  type InternalAxiosRequestConfig,
} from 'axios'

import { BizCode, type ApiResponse, type LoginResult } from '@/types/api'
import { clearTokens, getAccessToken, getRefreshToken, setTokens } from '@/utils/token'

/** 业务/网络异常的统一样式 */
export class ApiError extends Error {
  readonly code: number
  readonly httpStatus: number
  readonly requestId: string | null

  constructor(message: string, code: number, httpStatus: number, requestId: string | null = null) {
    super(message)
    this.name = 'ApiError'
    this.code = code
    this.httpStatus = httpStatus
    this.requestId = requestId
  }

  /** 是否为登录态失效，调用方据此跳转登录页 */
  get isUnauthorized(): boolean {
    return (
      this.httpStatus === 401 ||
      this.code === BizCode.UNAUTHORIZED ||
      this.code === BizCode.TOKEN_EXPIRED
    )
  }
}

const http: AxiosInstance = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  timeout: 30_000,
  headers: { 'Content-Type': 'application/json' },
})

// ------------------------------ 请求拦截：注入 JWT ------------------------------

http.interceptors.request.use((config) => {
  const token = getAccessToken()
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

// ------------------------------ 令牌自动刷新 ------------------------------

/** 刷新中的共享 Promise，避免并发请求触发多次刷新 */
let refreshPromise: Promise<string> | null = null

/** 未授权时的回调，由路由层注册，避免 http 模块直接依赖 router（循环依赖） */
let onUnauthorized: (() => void) | null = null

export function setUnauthorizedHandler(handler: () => void): void {
  onUnauthorized = handler
}

async function refreshAccessToken(): Promise<string> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) {
    throw new ApiError('登录状态已失效，请重新登录', BizCode.UNAUTHORIZED, 401)
  }

  // 使用裸 axios，避免再次进入本拦截器造成递归
  const response = await axios.post<ApiResponse<LoginResult>>(
    `${import.meta.env.VITE_API_BASE_URL || '/api/v1'}/auth/refresh`,
    { refresh_token: refreshToken },
    { timeout: 15_000, headers: { 'Content-Type': 'application/json' } },
  )
  const body = response.data
  if (body.code !== BizCode.OK || !body.data) {
    throw new ApiError(body.message || '登录状态已失效', body.code, 401, body.request_id)
  }
  setTokens(body.data.token.access_token, body.data.token.refresh_token)
  return body.data.token.access_token
}

/** 判定该请求是否可尝试刷新令牌 */
function isRefreshable(config?: InternalAxiosRequestConfig): boolean {
  if (!config) return false
  const url = config.url ?? ''
  // 认证相关接口本身不需要刷新
  if (url.includes('/auth/login') || url.includes('/auth/refresh') || url.includes('/auth/register')) {
    return false
  }
  return Boolean(getRefreshToken())
}

// ------------------------------ 响应拦截 ------------------------------

http.interceptors.response.use(
  (response) => {
    const body = response.data as ApiResponse<unknown> | undefined
    if (body && typeof body === 'object' && 'code' in body) {
      if (body.code === BizCode.OK) {
        return body.data as never
      }
      throw new ApiError(
        body.message || '请求失败',
        body.code,
        response.status,
        body.request_id ?? null,
      )
    }
    return response.data as never
  },
  async (error: AxiosError<ApiResponse<unknown>>) => {
    const status = error.response?.status ?? 0
    const original = error.config as (InternalAxiosRequestConfig & { _retried?: boolean }) | undefined

    // 401 且未重试过：尝试刷新令牌后重放原请求
    if (status === 401 && original && !original._retried && isRefreshable(original)) {
      original._retried = true
      try {
        if (!refreshPromise) {
          refreshPromise = refreshAccessToken().finally(() => {
            refreshPromise = null
          })
        }
        const newToken = await refreshPromise
        original.headers.Authorization = `Bearer ${newToken}`
        return http.request(original)
      } catch {
        clearTokens()
        onUnauthorized?.()
        // 继续走下面的错误归一化
      }
    }

    const body = error.response?.data
    const requestId = body?.request_id ?? (error.response?.headers?.['x-request-id'] as string) ?? null

    if (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT') {
      return Promise.reject(
        new ApiError('请求超时，请检查网络或稍后重试', BizCode.TIMEOUT, status, requestId),
      )
    }
    if (status === 0) {
      return Promise.reject(
        new ApiError('无法连接后端服务，请确认服务已启动', BizCode.DEPENDENCY_ERROR, 0, requestId),
      )
    }
    if (body && typeof body === 'object' && typeof body.code === 'number') {
      return Promise.reject(new ApiError(body.message || '请求失败', body.code, status, requestId))
    }
    return Promise.reject(
      new ApiError(error.message || '请求失败', BizCode.INTERNAL_ERROR, status, requestId),
    )
  },
)

/** 类型安全的请求方法：返回值已由拦截器拆包为 ApiResponse.data */
export const request = {
  get<T>(url: string, config?: AxiosRequestConfig): Promise<T> {
    return http.get(url, config) as unknown as Promise<T>
  },
  post<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
    return http.post(url, data, config) as unknown as Promise<T>
  },
  put<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
    return http.put(url, data, config) as unknown as Promise<T>
  },
  patch<T>(url: string, data?: unknown, config?: AxiosRequestConfig): Promise<T> {
    return http.patch(url, data, config) as unknown as Promise<T>
  },
  delete<T>(url: string, config?: AxiosRequestConfig): Promise<T> {
    return http.delete(url, config) as unknown as Promise<T>
  },
}

export default http
