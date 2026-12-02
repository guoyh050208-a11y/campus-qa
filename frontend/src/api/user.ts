/** 用户接口：个人资料、修改密码、认证会话。 */

import { request } from '@/api/http'
import type {
  LoginResult,
  MyPermissions,
  RegisterPayload,
  UpdateProfilePayload,
  UserProfile,
} from '@/types/api'

/** 学生注册 */
export function register(payload: RegisterPayload): Promise<UserProfile> {
  return request.post<UserProfile>('/auth/register', payload)
}

/** 登录 */
export function login(username: string, password: string): Promise<LoginResult> {
  return request.post<LoginResult>('/auth/login', { username, password })
}

/** 退出登录（撤销服务端会话） */
export function logout(refreshToken: string | null): Promise<{ logged_out: boolean }> {
  return request.post<{ logged_out: boolean }>('/auth/logout', { refresh_token: refreshToken })
}

/** 获取当前登录用户 */
export function fetchCurrentUser(): Promise<UserProfile> {
  return request.get<UserProfile>('/auth/me')
}

/** 获取当前用户权限点 */
export function fetchMyPermissions(): Promise<MyPermissions> {
  return request.get<MyPermissions>('/auth/me/permissions')
}

/** 查看个人资料 */
export function fetchProfile(): Promise<UserProfile> {
  return request.get<UserProfile>('/profile')
}

/** 修改个人资料 */
export function updateProfile(payload: UpdateProfilePayload): Promise<UserProfile> {
  return request.put<UserProfile>('/profile', payload)
}

/** 修改密码 */
export function changePassword(payload: {
  old_password: string
  new_password: string
  logout_other_devices: boolean
}): Promise<{ changed: boolean }> {
  return request.post<{ changed: boolean }>('/profile/password', payload)
}
