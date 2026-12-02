/** 管理端接口：用户管理、角色与权限。 */

import { request } from '@/api/http'
import type {
  PageData,
  RoleDetail,
  UserAdminItem,
  UserStatistics,
  UserStatus,
} from '@/types/api'

export interface UserListQuery {
  page?: number
  page_size?: number
  keyword?: string
  status?: UserStatus | ''
  role_code?: string
}

/** 用户列表（真实分页） */
export function fetchUsers(query: UserListQuery): Promise<PageData<UserAdminItem>> {
  return request.get<PageData<UserAdminItem>>('/admin/users', { params: query })
}

/** 用户详情 */
export function fetchUserDetail(userId: number): Promise<UserAdminItem> {
  return request.get<UserAdminItem>(`/admin/users/${userId}`)
}

/** 用户统计 */
export function fetchUserStatistics(): Promise<UserStatistics> {
  return request.get<UserStatistics>('/admin/users/stats')
}

/** 角色与权限清单 */
export function fetchRoles(): Promise<RoleDetail[]> {
  return request.get<RoleDetail[]>('/admin/roles')
}

/** 全部权限点 */
export function fetchPermissions(): Promise<string[]> {
  return request.get<string[]>('/admin/permissions')
}

/** 创建用户 */
export function createUser(payload: {
  username: string
  password: string
  role_codes: string[]
  email?: string | null
  real_name?: string | null
  student_no?: string | null
  college?: string | null
  major?: string | null
  grade?: string | null
}): Promise<{ user: UserAdminItem; initial_password: string }> {
  return request.post<{ user: UserAdminItem; initial_password: string }>('/admin/users', payload)
}

/** 修改用户状态 */
export function updateUserStatus(
  userId: number,
  status: UserStatus,
  reason?: string,
): Promise<UserAdminItem> {
  return request.patch<UserAdminItem>(`/admin/users/${userId}/status`, { status, reason })
}

/** 修改用户角色 */
export function updateUserRoles(
  userId: number,
  roleCodes: string[],
  reason?: string,
): Promise<UserAdminItem> {
  return request.patch<UserAdminItem>(`/admin/users/${userId}/roles`, {
    role_codes: roleCodes,
    reason,
  })
}

/** 重置用户密码 */
export function resetUserPassword(
  userId: number,
  newPassword?: string,
): Promise<{ user_id: number; new_password: string }> {
  return request.post<{ user_id: number; new_password: string }>(
    `/admin/users/${userId}/reset-password`,
    { new_password: newPassword ?? null },
  )
}

/** 当前管理端身份上下文 */
export function fetchAdminContext(): Promise<{
  user_id: number
  username: string
  roles: string[]
  is_superuser: boolean
  permissions: string[]
}> {
  return request.get('/admin/me/context')
}
