/**
 * 令牌存储。
 *
 * 为什么用 localStorage：本项目为前后端分离的校内系统，前端不渲染任何服务端模板，
 * 不存在 XSS 注入点与服务端会话混用的问题；同时 SSE 流式请求需要在前端 JS 中
 * 读取令牌（原生 EventSource 无法携带请求头）。安全上以「访问令牌短有效期 +
 * 刷新令牌可撤销 + 后端逐请求校验账号状态」为主，详见 docs/阶段2 安全说明。
 */

const ACCESS_TOKEN_KEY = 'campus_qa_access_token'
const REFRESH_TOKEN_KEY = 'campus_qa_refresh_token'

export function getAccessToken(): string {
  return localStorage.getItem(ACCESS_TOKEN_KEY) ?? ''
}

export function getRefreshToken(): string {
  return localStorage.getItem(REFRESH_TOKEN_KEY) ?? ''
}

export function setTokens(accessToken: string, refreshToken: string): void {
  localStorage.setItem(ACCESS_TOKEN_KEY, accessToken)
  if (refreshToken) {
    localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken)
  }
}

export function clearTokens(): void {
  localStorage.removeItem(ACCESS_TOKEN_KEY)
  localStorage.removeItem(REFRESH_TOKEN_KEY)
}

export function hasToken(): boolean {
  return Boolean(getAccessToken())
}
