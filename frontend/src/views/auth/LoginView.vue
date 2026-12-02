<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import { useUserStore } from '@/stores/user'

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

const activeTab = ref<'login' | 'register'>('login')
const submitting = ref(false)
const loginFormRef = ref()

const loginForm = reactive({
  username: '',
  password: '',
})

const registerForm = reactive({
  username: '',
  password: '',
  confirmPassword: '',
  real_name: '',
  student_no: '',
  college: '',
  major: '',
  grade: '',
})

const loginRules = {
  username: [
    { required: true, message: '请输入学号或工号', trigger: 'blur' },
    { min: 2, max: 64, message: '长度为 2 到 64 个字符', trigger: 'blur' },
  ],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }],
}

const registerRules = {
  username: [
    { required: true, message: '请输入登录名（建议使用学号）', trigger: 'blur' },
    {
      pattern: /^[A-Za-z0-9_-]{4,32}$/,
      message: '只能包含字母、数字、下划线或短横线，长度 4-32 位',
      trigger: 'blur',
    },
  ],
  password: [
    { required: true, message: '请输入密码', trigger: 'blur' },
    { min: 8, max: 64, message: '密码长度 8-64 位', trigger: 'blur' },
  ],
  confirmPassword: [
    { required: true, message: '请再次输入密码', trigger: 'blur' },
    {
      validator: (_rule: unknown, value: string, callback: (error?: Error) => void) => {
        if (value !== registerForm.password) {
          callback(new Error('两次输入的密码不一致'))
          return
        }
        callback()
      },
      trigger: 'blur',
    },
  ],
}

const redirectTarget = computed(() => (route.query.redirect as string) || '/')

async function handleLogin() {
  const form = loginFormRef.value
  if (form) {
    const valid = await form.validate().catch(() => false)
    if (!valid) return
  }

  submitting.value = true
  try {
    await userStore.login(loginForm.username.trim(), loginForm.password)
    ElMessage.success('登录成功')
    await router.replace(redirectTarget.value)
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '登录失败，请稍后重试')
  } finally {
    submitting.value = false
  }
}

async function handleRegister() {
  if (!registerForm.username || !registerForm.password) {
    ElMessage.warning('请填写登录名与密码')
    return
  }
  if (registerForm.password !== registerForm.confirmPassword) {
    ElMessage.warning('两次输入的密码不一致')
    return
  }

  submitting.value = true
  try {
    await userStore.register({
      username: registerForm.username.trim(),
      password: registerForm.password,
      real_name: registerForm.real_name || null,
      student_no: registerForm.student_no || null,
      college: registerForm.college || null,
      major: registerForm.major || null,
      grade: registerForm.grade || null,
    })
    ElMessage.success('注册成功，请使用新账号登录')
    loginForm.username = registerForm.username.trim()
    loginForm.password = ''
    activeTab.value = 'login'
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '注册失败，请稍后重试')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="login">
    <!-- 左侧：服务说明，采用信息型排版而非宣传页 -->
    <aside class="login__aside">
      <div class="login__brand">
        <span class="login__brand-mark" aria-hidden="true">校</span>
        <div>
          <h1>面向校园事务的可溯源多智能体问答系统设计与实现</h1>
          <p>教务处 · 学生工作处 · 后勤保障处 联合知识库</p>
        </div>
      </div>

      <ul class="login__points">
        <li>
          <strong>有来源</strong>
          <span>回答标注文档标题、发布部门、页码与发布日期，可回溯原文</span>
        </li>
        <li>
          <strong>有边界</strong>
          <span>仅依据校内已审核公开资料作答，证据不足时明确说明无法确认</span>
        </li>
        <li>
          <strong>不越权</strong>
          <span>涉及个人成绩、处分、资助资格与审批结果时，不替代学校作出决定</span>
        </li>
      </ul>

      <p class="login__tip">
        首次使用请先注册学生账号；管理端账号由系统管理员统一创建。
      </p>
    </aside>

    <!-- 右侧：登录 / 注册 -->
    <section class="login__panel">
      <el-tabs v-model="activeTab" class="login__tabs">
        <el-tab-pane label="账号登录" name="login">
          <el-form
            ref="loginFormRef"
            :model="loginForm"
            :rules="loginRules"
            label-position="top"
            size="large"
            @submit.prevent="handleLogin"
          >
            <el-form-item label="学号 / 工号" prop="username">
              <el-input
                v-model="loginForm.username"
                placeholder="请输入学号或工号"
                clearable
                autocomplete="username"
              />
            </el-form-item>
            <el-form-item label="密码" prop="password">
              <el-input
                v-model="loginForm.password"
                type="password"
                placeholder="请输入密码"
                show-password
                autocomplete="current-password"
                @keyup.enter="handleLogin"
              />
            </el-form-item>
            <el-button
              type="primary"
              size="large"
              class="login__submit"
              :loading="submitting"
              @click="handleLogin"
            >
              登录
            </el-button>
          </el-form>
        </el-tab-pane>

        <el-tab-pane label="学生注册" name="register">
          <el-form :model="registerForm" :rules="registerRules" label-position="top" size="default">
            <div class="login__grid">
              <el-form-item label="登录名（建议使用学号）" prop="username">
                <el-input v-model="registerForm.username" placeholder="字母/数字/下划线，4-32 位" />
              </el-form-item>
              <el-form-item label="学号" prop="student_no">
                <el-input v-model="registerForm.student_no" placeholder="选填" />
              </el-form-item>
              <el-form-item label="密码" prop="password">
                <el-input
                  v-model="registerForm.password"
                  type="password"
                  placeholder="至少 8 位，含字母与数字"
                  show-password
                />
              </el-form-item>
              <el-form-item label="确认密码" prop="confirmPassword">
                <el-input
                  v-model="registerForm.confirmPassword"
                  type="password"
                  placeholder="请再次输入密码"
                  show-password
                />
              </el-form-item>
              <el-form-item label="姓名" prop="real_name">
                <el-input v-model="registerForm.real_name" placeholder="选填" />
              </el-form-item>
              <el-form-item label="年级" prop="grade">
                <el-input v-model="registerForm.grade" placeholder="如 2023" />
              </el-form-item>
              <el-form-item label="学院" prop="college">
                <el-input v-model="registerForm.college" placeholder="选填" />
              </el-form-item>
              <el-form-item label="专业" prop="major">
                <el-input v-model="registerForm.major" placeholder="选填" />
              </el-form-item>
            </div>

            <el-alert
              type="info"
              :closable="false"
              show-icon
              title="注册账号默认为学生身份，仅可进行事务问答与查看个人记录。"
            />

            <el-button
              type="primary"
              size="large"
              class="login__submit"
              :loading="submitting"
              @click="handleRegister"
            >
              注册账号
            </el-button>
          </el-form>
        </el-tab-pane>
      </el-tabs>

      <div class="disclaimer-bar login__disclaimer">
        <span>本系统回答仅依据校内已审核公开资料生成，请以学校最新正式通知为准。</span>
      </div>
    </section>
  </div>
</template>

<style scoped lang="scss">
.login {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 460px;
  gap: var(--space-xl);
  align-items: start;
  min-height: 100vh;
  padding: 48px var(--space-xl);
  background: var(--c-bg-page);
}

.login__aside {
  max-width: 560px;
  margin-left: auto;
}

.login__brand {
  display: flex;
  align-items: center;
  gap: var(--space-md);
  margin-bottom: var(--space-xl);

  h1 {
    font-size: 22px;
    letter-spacing: 0.5px;
  }

  p {
    margin: 4px 0 0;
    font-size: 13px;
    color: var(--c-text-secondary);
  }
}

.login__brand-mark {
  display: grid;
  place-items: center;
  width: 46px;
  height: 46px;
  font-size: 24px;
  font-weight: 700;
  color: #fff;
  background: var(--c-primary);
  border-radius: var(--radius-md);
}

.login__points {
  margin: 0 0 var(--space-lg);
  padding: 0;
  list-style: none;
  border: 1px solid var(--c-border);
  border-radius: var(--radius-md);
  background: var(--c-bg-panel);

  li {
    padding: 12px var(--space-lg);
    border-bottom: 1px solid var(--c-border);

    &:last-child {
      border-bottom: none;
    }
  }

  strong {
    display: inline-block;
    min-width: 62px;
    color: var(--c-primary);
  }

  span {
    font-size: 13.5px;
    color: var(--c-text-regular);
  }
}

.login__tip {
  margin: 0;
  font-size: 13px;
  color: var(--c-text-secondary);
}

.login__panel {
  width: 100%;
  padding: var(--space-lg) var(--space-xl) var(--space-xl);
  background: var(--c-bg-panel);
  border: 1px solid var(--c-border);
  border-top: 3px solid var(--c-primary);
  border-radius: var(--radius-md);
}

.login__tabs {
  margin-bottom: var(--space-sm);
}

.login__grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0 var(--space-md);
}

.login__submit {
  width: 100%;
  margin-top: var(--space-md);
}

.login__disclaimer {
  margin-top: var(--space-lg);
}

@media (max-width: 1080px) {
  .login {
    grid-template-columns: minmax(0, 1fr);
    padding: var(--space-lg);
  }

  .login__aside {
    margin: 0;
  }
}
</style>
