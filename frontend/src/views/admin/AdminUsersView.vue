<script setup lang="ts">
/**
 * 用户管理（管理端）。
 *
 * 权限拆分与后端保持一致：
 * - user:manage：新建用户、修改账号状态、重置密码
 * - role:manage：调整用户角色（后端不允许授予超级管理员身份）
 * 前端只控制入口显隐，真正的校验始终在后端。
 */
import { ElMessage, ElMessageBox, type CheckboxGroupValueType, type FormRules } from 'element-plus'
import { computed, nextTick, onMounted, reactive, ref } from 'vue'

import * as adminApi from '@/api/admin'
import { ApiError } from '@/api/http'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import PaginationBar from '@/components/PaginationBar.vue'
import { useUserStore } from '@/stores/user'
import type { RoleDetail, UserAdminItem, UserStatistics, UserStatus } from '@/types/api'

/** 账号状态字典（与后端 UserStatus 一致） */
const STATUS_OPTIONS: { code: UserStatus; label: string }[] = [
  { code: 'active', label: '正常' },
  { code: 'disabled', label: '已禁用' },
  { code: 'locked', label: '已锁定' },
]

const userStore = useUserStore()

/** 是否可执行 user:manage 类写操作 */
const canManageUsers = computed(() => userStore.can('user:manage'))
/** 是否可执行 role:manage 类写操作（调整角色接口要求该权限点） */
const canManageRoles = computed(() => userStore.can('role:manage'))
/** 无任何写权限时为只读模式 */
const isReadOnly = computed(() => !canManageUsers.value && !canManageRoles.value)

// ------------------------------ 列表状态 ------------------------------

const loading = ref(false)
const errorText = ref('')
const items = ref<UserAdminItem[]>([])
const total = ref(0)

const query = reactive({
  page: 1,
  page_size: 10,
  keyword: '',
  status: '' as UserStatus | '',
  role_code: '',
})

// ------------------------------ 概览统计 ------------------------------

const statistics = ref<UserStatistics | null>(null)
const statsLoading = ref(false)
const statsError = ref('')

// ------------------------------ 角色清单 ------------------------------

const roles = ref<RoleDetail[]>([])
const rolesLoading = ref(false)
const rolesError = ref('')

// ------------------------------ 修改状态 ------------------------------

const statusDialogVisible = ref(false)
const statusSubmitting = ref(false)
const statusTarget = ref<UserAdminItem | null>(null)
const statusForm = reactive({ status: 'active' as UserStatus, reason: '' })

// ------------------------------ 调整角色 ------------------------------

const roleDialogVisible = ref(false)
const roleSubmitting = ref(false)
const roleTarget = ref<UserAdminItem | null>(null)
const roleSelection = ref<CheckboxGroupValueType>([])
const roleForm = reactive({ reason: '' })

// ------------------------------ 新建用户 ------------------------------

const createDialogVisible = ref(false)
const createSubmitting = ref(false)
const createFormRef = ref()
const createForm = reactive({
  username: '',
  password: '',
  role_codes: [] as CheckboxGroupValueType,
  email: '',
  real_name: '',
  student_no: '',
  college: '',
  major: '',
  grade: '',
})

/** 校验规则与后端约束保持一致：登录名 4-32 位、密码 8-64 位且含字母与数字 */
const createRules: FormRules = {
  username: [
    { required: true, message: '请输入登录名', trigger: 'blur' },
    {
      pattern: /^[A-Za-z0-9_-]{4,32}$/,
      message: '登录名只能包含字母、数字、下划线或短横线，长度 4-32 位',
      trigger: 'blur',
    },
  ],
  password: [
    { required: true, message: '请输入初始密码', trigger: 'blur' },
    { min: 8, max: 64, message: '密码长度需为 8-64 位', trigger: 'blur' },
    {
      pattern: /^(?=.*[A-Za-z])(?=.*\d).+$/,
      message: '密码需同时包含字母与数字',
      trigger: 'blur',
    },
  ],
  role_codes: [{ type: 'array', required: true, message: '请至少选择一个角色', trigger: 'change' }],
  email: [{ type: 'email', message: '邮箱格式不正确', trigger: 'blur' }],
}

// ------------------------------ 计算属性 ------------------------------

const isEmpty = computed(() => !loading.value && !errorText.value && items.value.length === 0)

// ------------------------------ 数据加载 ------------------------------

async function loadUsers() {
  loading.value = true
  errorText.value = ''
  try {
    const params: adminApi.UserListQuery = { page: query.page, page_size: query.page_size }
    if (query.keyword.trim()) params.keyword = query.keyword.trim()
    if (query.status) params.status = query.status
    if (query.role_code) params.role_code = query.role_code

    const result = await adminApi.fetchUsers(params)
    items.value = result.items
    total.value = result.meta.total
  } catch (error) {
    items.value = []
    total.value = 0
    errorText.value = error instanceof ApiError ? error.message : '加载失败'
  } finally {
    loading.value = false
  }
}

async function loadStatistics() {
  statsLoading.value = true
  statsError.value = ''
  try {
    statistics.value = await adminApi.fetchUserStatistics()
  } catch (error) {
    statistics.value = null
    statsError.value = error instanceof ApiError ? error.message : '统计加载失败'
  } finally {
    statsLoading.value = false
  }
}

async function loadRoles() {
  rolesLoading.value = true
  rolesError.value = ''
  try {
    roles.value = await adminApi.fetchRoles()
  } catch (error) {
    roles.value = []
    rolesError.value = error instanceof ApiError ? error.message : '角色清单加载失败'
  } finally {
    rolesLoading.value = false
  }
}

function handleSearch() {
  query.page = 1
  void loadUsers()
}

/** 清空全部筛选条件并重新查询 */
function resetQuery() {
  query.keyword = ''
  query.status = ''
  query.role_code = ''
  query.page = 1
  void loadUsers()
}

function handlePageChange(page: number) {
  query.page = page
  void loadUsers()
}

function handlePageSizeChange(pageSize: number) {
  query.page_size = pageSize
  query.page = 1
  void loadUsers()
}

function refresh() {
  void loadStatistics()
  void loadUsers()
}

// ------------------------------ 修改状态 ------------------------------

function openStatusDialog(row: UserAdminItem) {
  statusTarget.value = row
  statusForm.status = row.status
  statusForm.reason = ''
  statusDialogVisible.value = true
}

async function submitStatusChange() {
  const target = statusTarget.value
  if (!target) return
  if (statusForm.status === target.status) {
    ElMessage.warning('目标状态与当前状态相同，无需修改')
    return
  }

  statusSubmitting.value = true
  try {
    await adminApi.updateUserStatus(
      target.id,
      statusForm.status,
      statusForm.reason.trim() || undefined,
    )
    ElMessage.success('用户状态已更新')
    statusDialogVisible.value = false
    await Promise.all([loadUsers(), loadStatistics()])
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '修改状态失败')
  } finally {
    statusSubmitting.value = false
  }
}

// ------------------------------ 调整角色 ------------------------------

function openRoleDialog(row: UserAdminItem) {
  roleTarget.value = row
  roleSelection.value = row.roles.map((item) => item.code)
  roleForm.reason = ''
  roleDialogVisible.value = true
}

async function submitRoleChange() {
  const target = roleTarget.value
  if (!target) return
  if (!roleSelection.value.length) {
    ElMessage.warning('请至少选择一个角色')
    return
  }

  roleSubmitting.value = true
  try {
    await adminApi.updateUserRoles(
      target.id,
      roleSelection.value.map((code) => String(code)),
      roleForm.reason.trim() || undefined,
    )
    ElMessage.success('用户角色已更新')
    roleDialogVisible.value = false
    await loadUsers()
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '调整角色失败')
  } finally {
    roleSubmitting.value = false
  }
}

// ------------------------------ 重置密码 ------------------------------

async function handleResetPassword(row: UserAdminItem) {
  try {
    await ElMessageBox.confirm(
      `将为「${row.username}」生成新的随机密码，该用户全部登录会话会立即失效。是否继续？`,
      '重置密码',
      { type: 'warning', confirmButtonText: '确认重置', cancelButtonText: '取消' },
    )
  } catch {
    return // 用户取消
  }

  try {
    const result = await adminApi.resetUserPassword(row.id)
    await ElMessageBox.alert(
      `新密码：${result.new_password}。该密码仅展示这一次，请立即转告用户，并提醒其首次登录后自行修改；重置后该用户的全部登录会话已失效。`,
      '密码已重置',
      { confirmButtonText: '我已记录', type: 'success' },
    ).catch(() => undefined)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '重置密码失败')
  }
}

// ------------------------------ 新建用户 ------------------------------

function openCreateDialog() {
  createForm.username = ''
  createForm.password = ''
  createForm.role_codes = []
  createForm.email = ''
  createForm.real_name = ''
  createForm.student_no = ''
  createForm.college = ''
  createForm.major = ''
  createForm.grade = ''
  createDialogVisible.value = true
  void nextTick(() => createFormRef.value?.clearValidate())
}

async function submitCreate() {
  const valid = await createFormRef.value?.validate().catch(() => false)
  if (!valid) return

  const payload: Parameters<typeof adminApi.createUser>[0] = {
    username: createForm.username.trim(),
    password: createForm.password,
    role_codes: createForm.role_codes.map((code) => String(code)),
  }
  if (createForm.email.trim()) payload.email = createForm.email.trim()
  if (createForm.real_name.trim()) payload.real_name = createForm.real_name.trim()
  if (createForm.student_no.trim()) payload.student_no = createForm.student_no.trim()
  if (createForm.college.trim()) payload.college = createForm.college.trim()
  if (createForm.major.trim()) payload.major = createForm.major.trim()
  if (createForm.grade.trim()) payload.grade = createForm.grade.trim()

  createSubmitting.value = true
  try {
    const result = await adminApi.createUser(payload)
    createDialogVisible.value = false
    await Promise.all([loadUsers(), loadStatistics()])
    await ElMessageBox.alert(
      `用户「${result.user.username}」已创建，初始密码：${result.initial_password}。初始密码仅展示这一次，请立即转告用户，并提醒其首次登录后自行修改。`,
      '用户已创建',
      { confirmButtonText: '我已记录', type: 'success' },
    ).catch(() => undefined)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '创建用户失败')
  } finally {
    createSubmitting.value = false
  }
}

// ------------------------------ 展示辅助 ------------------------------

function statusLabel(code: string): string {
  return STATUS_OPTIONS.find((item) => item.code === code)?.label ?? code
}

function statusTagType(code: string): 'success' | 'info' | 'danger' {
  if (code === 'active') return 'success'
  if (code === 'locked') return 'danger'
  return 'info'
}

/** 是否为当前登录账号：后端不允许修改自己的状态与角色 */
function isSelf(row: UserAdminItem): boolean {
  return userStore.profile?.id === row.id
}

/** 统一时间格式 YYYY-MM-DD HH:mm */
function formatTime(value: string | null): string {
  return value ? value.replace('T', ' ').slice(0, 16) : '—'
}

onMounted(() => {
  void loadUsers()
  void loadStatistics()
  void loadRoles()
})
</script>

<template>
  <div class="users">
    <PageHeader
      title="用户管理"
      description="维护账号状态、角色授权与密码重置；写操作由后端逐次校验权限点，前端仅控制入口显隐。"
      :breadcrumb="[{ label: '管理概览', to: '/admin' }]"
    >
      <template #actions>
        <el-button size="small" :loading="loading" @click="refresh">刷新</el-button>
        <el-button v-if="canManageUsers" size="small" type="primary" @click="openCreateDialog">
          新建用户
        </el-button>
      </template>
    </PageHeader>

    <el-alert
      v-if="isReadOnly"
      type="info"
      :closable="false"
      show-icon
      title="当前账号仅可查看"
      description="当前账号具备用户查看权限，但不具备 user:manage / role:manage 权限，本页为只读模式。如需调整账号，请联系系统管理员。"
    />

    <section class="panel">
      <div class="panel__header">
        <h2>用户概览</h2>
        <span class="text-small text-secondary">数据来自后端实时统计</span>
      </div>
      <div class="panel__body">
        <DataState
          :loading="statsLoading"
          :error="statsError"
          :skeleton-rows="1"
          min-height="72px"
          @retry="loadStatistics"
        >
          <div class="users__stats">
            <div class="stat">
              <span class="stat__label">用户总数</span>
              <strong class="stat__value">{{ statistics?.total ?? '—' }}</strong>
            </div>
            <div class="stat">
              <span class="stat__label">正常</span>
              <strong class="stat__value">{{ statistics?.active ?? '—' }}</strong>
            </div>
            <div class="stat">
              <span class="stat__label">已禁用</span>
              <strong class="stat__value">{{ statistics?.disabled ?? '—' }}</strong>
            </div>
            <div class="stat">
              <span class="stat__label">已锁定</span>
              <strong class="stat__value">{{ statistics?.locked ?? '—' }}</strong>
            </div>
          </div>
        </DataState>
      </div>
    </section>

    <section class="panel users__panel">
      <div class="panel__header">
        <h2>用户列表</h2>
        <span class="text-small text-secondary">写操作成功后会自动刷新列表</span>
      </div>

      <div class="panel__body users__filters">
        <el-input
          v-model="query.keyword"
          placeholder="关键词（用户名 / 姓名 / 学号）"
          clearable
          style="width: 240px"
          @keyup.enter="handleSearch"
        />

        <el-select v-model="query.status" placeholder="账号状态" clearable style="width: 140px">
          <el-option
            v-for="item in STATUS_OPTIONS"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>

        <el-select
          v-model="query.role_code"
          :placeholder="roles.length ? '角色' : '角色清单不可用'"
          :disabled="!roles.length"
          clearable
          style="width: 160px"
        >
          <el-option
            v-for="item in roles"
            :key="item.code"
            :label="item.name"
            :value="item.code"
          />
        </el-select>

        <el-button type="primary" @click="handleSearch">查询</el-button>
        <el-button @click="resetQuery">重置</el-button>
      </div>

      <el-alert
        v-if="rolesError"
        type="warning"
        :closable="false"
        show-icon
        title="角色清单加载失败"
        :description="`${rolesError}（角色筛选与角色调整暂不可用，可按关键词与状态查询）`"
        class="users__notice"
      />

      <div class="users__state">
        <DataState
          :loading="loading"
          :error="errorText"
          :empty="isEmpty"
          empty-title="没有符合条件的用户"
          empty-hint="可以调整或清空筛选条件后重新查询。"
          min-height="180px"
          @retry="loadUsers"
        >
          <div class="table-scroll">
            <el-table :data="items" border stripe size="default">
              <el-table-column prop="id" label="ID" width="70" />
              <el-table-column label="用户名" width="120">
                <template #default="{ row }">{{ row.username }}</template>
              </el-table-column>
              <el-table-column label="姓名" width="100">
                <template #default="{ row }">{{ row.real_name || '—' }}</template>
              </el-table-column>
              <el-table-column label="学号" width="120">
                <template #default="{ row }">
                  <span class="mono">{{ row.student_no || '—' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="学院" width="140" show-overflow-tooltip>
                <template #default="{ row }">{{ row.college || '—' }}</template>
              </el-table-column>
              <el-table-column label="专业" width="140" show-overflow-tooltip>
                <template #default="{ row }">{{ row.major || '—' }}</template>
              </el-table-column>
              <el-table-column label="年级" width="80">
                <template #default="{ row }">{{ row.grade || '—' }}</template>
              </el-table-column>
              <el-table-column label="角色" width="170">
                <template #default="{ row }">
                  <div class="users__roles">
                    <el-tag v-if="row.is_superuser" size="small" type="warning" effect="plain">
                      超级管理员
                    </el-tag>
                    <el-tag
                      v-for="role in row.roles"
                      :key="role.code"
                      size="small"
                      effect="plain"
                    >
                      {{ role.name }}
                    </el-tag>
                    <span v-if="!row.roles.length && !row.is_superuser" class="text-secondary">
                      —
                    </span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag :type="statusTagType(row.status)" size="small" effect="plain">
                    {{ statusLabel(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="最后登录" width="150">
                <template #default="{ row }">{{ formatTime(row.last_login_at) }}</template>
              </el-table-column>
              <el-table-column label="创建时间" width="150">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="操作" width="220" fixed="right">
                <template #default="{ row }">
                  <template v-if="canManageUsers || canManageRoles">
                    <el-tooltip
                      v-if="canManageUsers && isSelf(row)"
                      content="不能修改自己的账号状态，请由其他管理员操作"
                      placement="top"
                    >
                      <span>
                        <el-button size="small" text disabled>修改状态</el-button>
                      </span>
                    </el-tooltip>
                    <el-button
                      v-else-if="canManageUsers"
                      size="small"
                      text
                      @click="openStatusDialog(row)"
                    >
                      修改状态
                    </el-button>

                    <el-tooltip
                      v-if="canManageRoles && row.is_superuser"
                      content="超级管理员的角色不可通过接口修改"
                      placement="top"
                    >
                      <span>
                        <el-button size="small" text disabled>调整角色</el-button>
                      </span>
                    </el-tooltip>
                    <el-tooltip
                      v-else-if="canManageRoles && isSelf(row)"
                      content="不能修改自己的角色，请由其他管理员操作"
                      placement="top"
                    >
                      <span>
                        <el-button size="small" text disabled>调整角色</el-button>
                      </span>
                    </el-tooltip>
                    <el-button
                      v-else-if="canManageRoles"
                      size="small"
                      text
                      @click="openRoleDialog(row)"
                    >
                      调整角色
                    </el-button>

                    <el-button
                      v-if="canManageUsers"
                      size="small"
                      text
                      @click="handleResetPassword(row)"
                    >
                      重置密码
                    </el-button>
                  </template>
                  <span v-else class="text-secondary">—</span>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </DataState>
      </div>

      <PaginationBar
        :page="query.page"
        :page-size="query.page_size"
        :total="total"
        :disabled="loading"
        @update:page="handlePageChange"
        @update:page-size="handlePageSizeChange"
      />
    </section>

    <!-- 修改账号状态 -->
    <el-dialog v-model="statusDialogVisible" title="修改账号状态" width="520px">
      <el-form label-width="90px">
        <el-form-item label="用户">
          <span>
            {{ statusTarget?.username || '—' }}
            <span v-if="statusTarget?.real_name" class="text-secondary">
              （{{ statusTarget.real_name }}）
            </span>
          </span>
        </el-form-item>
        <el-form-item label="当前状态">
          <el-tag v-if="statusTarget" :type="statusTagType(statusTarget.status)" size="small" effect="plain">
            {{ statusLabel(statusTarget.status) }}
          </el-tag>
        </el-form-item>
        <el-form-item label="目标状态">
          <el-select v-model="statusForm.status" style="width: 100%">
            <el-option
              v-for="item in STATUS_OPTIONS"
              :key="item.code"
              :label="item.label"
              :value="item.code"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="操作原因">
          <el-input
            v-model="statusForm.reason"
            type="textarea"
            :rows="2"
            maxlength="255"
            show-word-limit
            placeholder="选填，将写入审计日志"
          />
        </el-form-item>
      </el-form>

      <el-alert
        v-if="statusForm.status !== 'active'"
        type="warning"
        :closable="false"
        show-icon
        title="禁用或锁定会立即生效"
        description="目标用户的全部登录会话将被撤销；若目标是最后一名可用管理员，后端会拒绝该操作。"
      />

      <template #footer>
        <el-button @click="statusDialogVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="statusSubmitting"
          :disabled="!statusTarget || statusForm.status === statusTarget.status"
          @click="submitStatusChange"
        >
          确认修改
        </el-button>
      </template>
    </el-dialog>

    <!-- 调整用户角色 -->
    <el-dialog v-model="roleDialogVisible" title="调整用户角色" width="560px">
      <el-form label-width="90px">
        <el-form-item label="用户">
          <span>
            {{ roleTarget?.username || '—' }}
            <span v-if="roleTarget?.real_name" class="text-secondary">
              （{{ roleTarget.real_name }}）
            </span>
          </span>
        </el-form-item>

        <el-form-item label="角色">
          <DataState
            :loading="rolesLoading"
            :error="rolesError"
            :empty="!roles.length"
            empty-title="没有可分配的角色"
            empty-hint="未能获取角色清单，请确认当前账号具备 role:read 权限。"
            :skeleton-rows="2"
            min-height="60px"
            @retry="loadRoles"
          >
            <el-checkbox-group v-model="roleSelection" class="users__role-options">
              <el-checkbox v-for="role in roles" :key="role.code" :value="role.code">
                {{ role.name }}
                <span class="text-small text-secondary">（{{ role.code }}）</span>
              </el-checkbox>
            </el-checkbox-group>
          </DataState>
        </el-form-item>

        <el-form-item label="操作原因">
          <el-input
            v-model="roleForm.reason"
            type="textarea"
            :rows="2"
            maxlength="255"
            show-word-limit
            placeholder="选填，将写入审计日志"
          />
        </el-form-item>
      </el-form>

      <el-alert
        type="info"
        :closable="false"
        show-icon
        title="角色为整体替换，且不能授予超级管理员"
        description="提交后用户角色以勾选结果为准；接口无法授予超级管理员身份，非超级管理员账号只能授予自己权限范围内的角色（由后端校验）。"
      />

      <template #footer>
        <el-button @click="roleDialogVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="roleSubmitting"
          :disabled="!roles.length || !roleSelection.length"
          @click="submitRoleChange"
        >
          保存角色
        </el-button>
      </template>
    </el-dialog>

    <!-- 新建用户 -->
    <el-dialog v-model="createDialogVisible" title="新建用户" width="640px">
      <el-form ref="createFormRef" :model="createForm" :rules="createRules" label-width="110px">
        <el-form-item label="登录名" prop="username">
          <el-input v-model="createForm.username" placeholder="字母、数字、下划线或短横线，4-32 位" />
        </el-form-item>

        <el-form-item label="初始密码" prop="password">
          <el-input
            v-model="createForm.password"
            type="password"
            show-password
            placeholder="8-64 位，需同时包含字母与数字"
          />
        </el-form-item>

        <el-form-item label="角色" prop="role_codes">
          <DataState
            :loading="rolesLoading"
            :error="rolesError"
            :empty="!roles.length"
            empty-title="没有可分配的角色"
            empty-hint="未能获取角色清单，请确认当前账号具备 role:read 权限。"
            :skeleton-rows="2"
            min-height="60px"
            @retry="loadRoles"
          >
            <el-checkbox-group v-model="createForm.role_codes" class="users__role-options">
              <el-checkbox v-for="role in roles" :key="role.code" :value="role.code">
                {{ role.name }}
                <span class="text-small text-secondary">（{{ role.code }}）</span>
              </el-checkbox>
            </el-checkbox-group>
          </DataState>
        </el-form-item>

        <el-form-item label="邮箱" prop="email">
          <el-input v-model="createForm.email" placeholder="选填" maxlength="128" />
        </el-form-item>

        <el-form-item label="姓名">
          <el-input v-model="createForm.real_name" placeholder="选填" maxlength="64" />
        </el-form-item>

        <el-form-item label="学号">
          <el-input v-model="createForm.student_no" placeholder="选填" maxlength="32" />
        </el-form-item>

        <el-form-item label="学院">
          <el-input v-model="createForm.college" placeholder="选填" maxlength="64" />
        </el-form-item>

        <el-form-item label="专业">
          <el-input v-model="createForm.major" placeholder="选填" maxlength="64" />
        </el-form-item>

        <el-form-item label="年级">
          <el-input v-model="createForm.grade" placeholder="选填，如 2025" maxlength="16" />
        </el-form-item>
      </el-form>

      <el-alert
        type="info"
        :closable="false"
        show-icon
        title="初始密码只展示一次"
        description="创建成功后后端会返回实际使用的初始密码，请当场记录并转告用户，提醒其首次登录后自行修改；角色取自后端角色清单，本接口无法创建超级管理员身份。"
      />

      <template #footer>
        <el-button @click="createDialogVisible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="createSubmitting"
          :disabled="!roles.length"
          @click="submitCreate"
        >
          创建用户
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.users {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.users__stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--space-md);
}

.stat {
  padding: var(--space-md);
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
}

.stat__label {
  display: block;
  font-size: 12.5px;
  color: var(--c-text-secondary);
}

.stat__value {
  font-size: 22px;
  color: var(--c-primary);
}

.users__filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding-bottom: var(--space-sm);
}

.users__notice {
  margin: 0 var(--space-lg) var(--space-sm);
}

.users__state {
  min-height: 180px;
}

/* 加载 / 失败 / 空状态留出与表格一致的左右边距 */
.users__state :deep(.data-state__block),
.users__state :deep(.data-state__skeleton) {
  margin: var(--space-sm) var(--space-lg) var(--space-lg);
}

/* 小屏横向滚动：表格保持列宽可读，不压缩成多行文字 */
.table-scroll {
  overflow-x: auto;
}

.table-scroll :deep(.el-table) {
  min-width: 1560px;
}

.users__roles {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-xs);
}

.users__role-options {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-xs);
}

/* 分页条位于面板底部，跟随面板圆角 */
.users__panel :deep(.pagination-bar) {
  border-radius: 0 0 var(--radius-md) var(--radius-md);
}
</style>
