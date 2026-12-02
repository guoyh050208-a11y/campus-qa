<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import * as qaApi from '@/api/qa'
import type { MyFeedbackItem } from '@/api/qa'
import * as userApi from '@/api/user'
import PaginationBar from '@/components/PaginationBar.vue'
import StatusTag from '@/components/StatusTag.vue'
import { feedbackReasonLabel } from '@/config/feedback'
import { useUserStore } from '@/stores/user'
import type { UpdateProfilePayload } from '@/types/api'

const router = useRouter()
const userStore = useUserStore()

const activeTab = ref('info')
const savingProfile = ref(false)
const savingPassword = ref(false)

// ------------------------------ 我的反馈 ------------------------------

const feedbackItems = ref<MyFeedbackItem[]>([])
const feedbackLoading = ref(false)
const feedbackError = ref('')
const feedbackPage = ref(1)
const feedbackPageSize = ref(10)
const feedbackTotal = ref(0)
const feedbackLoaded = ref(false)

async function loadFeedback() {
  feedbackLoading.value = true
  feedbackError.value = ''
  try {
    const result = await qaApi.fetchMyFeedback({
      page: feedbackPage.value,
      page_size: feedbackPageSize.value,
    })
    feedbackItems.value = result.items
    feedbackTotal.value = result.meta.total
    feedbackLoaded.value = true
  } catch (error) {
    feedbackError.value = error instanceof ApiError ? error.message : '反馈记录加载失败'
    feedbackItems.value = []
    feedbackTotal.value = 0
  } finally {
    feedbackLoading.value = false
  }
}

/** 切到反馈标签页时再加载，避免进入个人中心就发请求 */
function handleTabChange(name: string | number) {
  if (name === 'feedback' && !feedbackLoaded.value) {
    void loadFeedback()
  }
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

const profileForm = reactive<UpdateProfilePayload>({
  email: '',
  real_name: '',
  college: '',
  major: '',
  grade: '',
})

const passwordForm = reactive({
  old_password: '',
  new_password: '',
  confirm_password: '',
  logout_other_devices: true,
})

function syncForm() {
  const profile = userStore.profile
  if (!profile) return
  profileForm.email = profile.email ?? ''
  profileForm.real_name = profile.real_name ?? ''
  profileForm.college = profile.college ?? ''
  profileForm.major = profile.major ?? ''
  profileForm.grade = profile.grade ?? ''
}

async function handleSaveProfile() {
  savingProfile.value = true
  try {
    const updated = await userApi.updateProfile(profileForm)
    userStore.setProfile(updated)
    ElMessage.success('资料已更新')
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '保存失败')
  } finally {
    savingProfile.value = false
  }
}

async function handleChangePassword() {
  if (!passwordForm.old_password || !passwordForm.new_password) {
    ElMessage.warning('请填写当前密码与新密码')
    return
  }
  if (passwordForm.new_password !== passwordForm.confirm_password) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }

  savingPassword.value = true
  try {
    await userApi.changePassword({
      old_password: passwordForm.old_password,
      new_password: passwordForm.new_password,
      logout_other_devices: passwordForm.logout_other_devices,
    })
    ElMessage.success('密码已修改')
    passwordForm.old_password = ''
    passwordForm.new_password = ''
    passwordForm.confirm_password = ''

    // 勾选注销其他设备时，当前会话仍有效，无需重新登录
    await userStore.loadCurrentUser()
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '修改失败')
  } finally {
    savingPassword.value = false
  }
}

async function handleLogout() {
  await userStore.logout()
  ElMessage.success('已退出登录')
  await router.replace({ name: 'login' })
}

onMounted(() => {
  syncForm()
})
</script>

<template>
  <div class="profile">
    <section class="panel">
      <div class="panel__header">
        <h2>个人中心</h2>
        <span class="text-small text-secondary">账号信息与密码管理</span>
      </div>

      <div class="panel__body">
        <el-descriptions v-if="userStore.profile" :column="3" border size="default">
          <el-descriptions-item label="登录名">
            {{ userStore.profile.username }}
          </el-descriptions-item>
          <el-descriptions-item label="学号">
            {{ userStore.profile.student_no || '-' }}
          </el-descriptions-item>
          <el-descriptions-item label="账号状态">
            <el-tag v-if="userStore.profile.status === 'active'" type="success" effect="plain">
              正常
            </el-tag>
            <el-tag v-else-if="userStore.profile.status === 'disabled'" type="danger" effect="plain">
              已禁用
            </el-tag>
            <el-tag v-else type="warning" effect="plain">已锁定</el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="角色">
            <el-tag
              v-for="role in userStore.profile.roles"
              :key="role.id"
              size="small"
              effect="plain"
              class="profile__role-tag"
            >
              {{ role.name }}
            </el-tag>
          </el-descriptions-item>
          <el-descriptions-item label="最近登录">
            {{ userStore.profile.last_login_at?.replace('T', ' ').slice(0, 19) || '-' }}
          </el-descriptions-item>
          <el-descriptions-item label="注册时间">
            {{ userStore.profile.created_at?.replace('T', ' ').slice(0, 19) || '-' }}
          </el-descriptions-item>
        </el-descriptions>
      </div>
    </section>

    <section class="panel">
      <div class="panel__header">
        <h2>资料与安全</h2>
      </div>

      <el-tabs v-model="activeTab" class="profile__tabs" @tab-change="handleTabChange">
        <el-tab-pane label="修改资料" name="info">
          <div class="profile__form">
            <el-form :model="profileForm" label-width="88px" size="default">
              <el-form-item label="姓名">
                <el-input v-model="profileForm.real_name" placeholder="请输入姓名" />
              </el-form-item>
              <el-form-item label="邮箱">
                <el-input v-model="profileForm.email" placeholder="用于接收通知，选填" />
              </el-form-item>
              <el-form-item label="学院">
                <el-input v-model="profileForm.college" placeholder="如 计算机学院" />
              </el-form-item>
              <el-form-item label="专业">
                <el-input v-model="profileForm.major" placeholder="如 软件工程" />
              </el-form-item>
              <el-form-item label="年级">
                <el-input v-model="profileForm.grade" placeholder="如 2023" />
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="savingProfile" @click="handleSaveProfile">
                  保存资料
                </el-button>
                <el-button @click="syncForm">重置</el-button>
              </el-form-item>
            </el-form>

            <el-alert
              type="info"
              :closable="false"
              show-icon
              title="登录名、学号、角色与账号状态由管理员维护，不能自行修改。"
            />
          </div>
        </el-tab-pane>

        <el-tab-pane label="修改密码" name="password">
          <div class="profile__form">
            <el-form :model="passwordForm" label-width="110px" size="default">
              <el-form-item label="当前密码">
                <el-input
                  v-model="passwordForm.old_password"
                  type="password"
                  show-password
                  placeholder="请输入当前密码"
                />
              </el-form-item>
              <el-form-item label="新密码">
                <el-input
                  v-model="passwordForm.new_password"
                  type="password"
                  show-password
                  placeholder="至少 8 位，含字母与数字"
                />
              </el-form-item>
              <el-form-item label="确认新密码">
                <el-input
                  v-model="passwordForm.confirm_password"
                  type="password"
                  show-password
                  placeholder="请再次输入新密码"
                />
              </el-form-item>
              <el-form-item label="其他设备">
                <el-checkbox v-model="passwordForm.logout_other_devices">
                  同时注销其他设备的登录状态
                </el-checkbox>
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="savingPassword" @click="handleChangePassword">
                  修改密码
                </el-button>
              </el-form-item>
            </el-form>

            <el-alert
              type="warning"
              :closable="false"
              show-icon
              title="新密码不得与当前密码相同，也不能与最近三次使用过的密码重复。"
            />
          </div>
        </el-tab-pane>

        <el-tab-pane label="我的反馈" name="feedback">
          <div class="profile__feedback">
            <p class="text-secondary profile__feedback-hint">
              这里只显示你自己提交过的反馈。管理员处理后会更新状态，处理说明不在学生端展示。
            </p>

            <p v-if="feedbackError" class="profile__error" role="alert">
              {{ feedbackError }}
              <el-button size="small" text @click="loadFeedback">重试</el-button>
            </p>

            <div v-else-if="feedbackLoading" class="profile__feedback-loading">正在加载…</div>

            <div v-else-if="!feedbackItems.length" class="profile__feedback-empty">
              <p>还没有提交过反馈</p>
              <p class="text-small text-secondary">
                在事务问答工作台每次回答下方可以点赞或点踩，点踩时可选择问题类型。
              </p>
              <el-button size="small" @click="router.push({ name: 'qa' })">去提问</el-button>
            </div>

            <template v-else>
              <div class="table-scroll">
                <table class="feedback-table">
                  <caption class="visually-hidden">我的反馈记录</caption>
                  <thead>
                    <tr>
                      <th scope="col">时间</th>
                      <th scope="col">被反馈的问题</th>
                      <th scope="col">类型</th>
                      <th scope="col">原因</th>
                      <th scope="col">补充说明</th>
                      <th scope="col">处理状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in feedbackItems" :key="item.id">
                      <td>{{ formatTime(item.created_at) }}</td>
                      <td class="feedback-table__question">{{ item.question || '—' }}</td>
                      <td><StatusTag :code="item.rating" kind="rating" /></td>
                      <td>{{ feedbackReasonLabel(item.reason_code) }}</td>
                      <td>{{ item.comment || '—' }}</td>
                      <td>
                        <StatusTag :code="String(item.handled)" kind="handled" />
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <PaginationBar
                v-model:page="feedbackPage"
                v-model:page-size="feedbackPageSize"
                :total="feedbackTotal"
                :page-sizes="[10, 20]"
                :disabled="feedbackLoading"
                @update:page="loadFeedback"
                @update:page-size="
                  () => {
                    feedbackPage = 1
                    loadFeedback()
                  }
                "
              />
            </template>
          </div>
        </el-tab-pane>

        <el-tab-pane label="登录状态" name="session">
          <div class="profile__form">
            <p class="text-secondary">
              退出登录会撤销服务端的刷新令牌，并使当前访问令牌立即失效。
              如在公共电脑上使用，请务必退出。
            </p>
            <el-button type="danger" plain @click="handleLogout">退出登录</el-button>
          </div>
        </el-tab-pane>
      </el-tabs>
    </section>
  </div>
</template>

<style scoped lang="scss">
.profile {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.profile__role-tag {
  margin-right: var(--space-xs);
}

.profile__tabs {
  padding: 0 var(--space-lg) var(--space-lg);
}

.profile__form {
  max-width: 520px;
}

.profile__feedback {
  width: 100%;
}

.profile__feedback-hint {
  margin: 0 0 var(--space-md);
  font-size: 13px;
}

.profile__error {
  margin: 0;
  font-size: 13px;
  color: var(--c-danger);
}

.profile__feedback-loading {
  padding: var(--space-lg) 0;
  font-size: 13px;
  color: var(--c-text-secondary);
}

.profile__feedback-empty {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  padding: var(--space-lg);
  background: var(--c-bg-subtle);
  border: 1px dashed var(--c-border-strong);
  border-radius: var(--radius-base);

  p {
    margin: 0;
    font-size: 13.5px;
  }
}

.feedback-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;

  th,
  td {
    padding: 8px var(--space-md);
    text-align: left;
    border-bottom: 1px solid var(--c-border);
    vertical-align: top;
  }

  th {
    font-weight: 600;
    color: var(--c-text-secondary);
    background: var(--c-bg-subtle);
    white-space: nowrap;
  }

  tbody tr:hover {
    background: var(--c-bg-subtle);
  }

  .feedback-table__question {
    max-width: 280px;
  }
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
