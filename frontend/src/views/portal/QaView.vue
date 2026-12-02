<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import * as qaApi from '@/api/qa'
import type { AskResult, Citation, ConversationItem, QaServiceInfo, TraceEvent } from '@/api/qa'
import QaTraceFlow from '@/components/QaTraceFlow.vue'
import { FEEDBACK_REASONS } from '@/config/feedback'
import { CROSS_DEPARTMENT_QUESTIONS, HANDBOOK_QUESTIONS } from '@/config/affairs'
import { useAppStore } from '@/stores/app'
import { useUserStore } from '@/stores/user'

const route = useRoute()
const router = useRouter()
const appStore = useAppStore()
const userStore = useUserStore()

// ------------------------------ 会话列表 ------------------------------

const conversations = ref<ConversationItem[]>([])
const conversationTotal = ref(0)
const conversationLoading = ref(false)
const conversationPage = ref(1)

// ------------------------------ 消息区 ------------------------------

interface ChatTurn {
  role: 'user' | 'assistant'
  content: string
  structured?: AskResult | null
  streaming?: boolean
  error?: string
  messageId?: number
  runId?: string
  traceEvents?: TraceEvent[]
}

const turns = ref<ChatTurn[]>([])
const question = ref('')
const asking = ref(false)
const activeConversationId = ref<number | null>(null)
const statusStage = ref('')
const statusMessage = ref('')
const batchLoading = ref(false)

/** 阶段 5：实时处理轨迹（只记录「正在做什么」，服务端不下发模型推理内容） */
interface StatusStep {
  stage: string
  label: string
  detail: string
}

const processingSteps = ref<StatusStep[]>([])

/** 右侧引用面板：展示最近一次回答的来源及实际涉及的办事信息 */
const activeResult = ref<AskResult | null>(null)
const activeCitation = ref<Citation | null>(null)
/** 处理轨迹默认收起；按消息下标记录展开状态，避免多条回答一起展开 */
const expandedTraces = ref<number[]>([])

async function toggleTrace(index: number) {
  const position = expandedTraces.value.indexOf(index)
  if (position >= 0) expandedTraces.value.splice(position, 1)
  else {
    expandedTraces.value.push(index)
    const turn = turns.value[index]
    const runId = turn?.runId ?? turn?.structured?.run_id
    if (runId && (!turn.traceEvents?.length || !turn.structured)) {
      try {
        turn.traceEvents = await qaApi.fetchRunTrace(runId)
      } catch (error) {
        ElMessage.error(error instanceof ApiError ? error.message : '读取执行轨迹失败')
      }
    }
  }
}

const serviceInfo = ref<QaServiceInfo | null>(null)

// ------------------------------ 推荐问题 ------------------------------

const RECOMMENDED = Object.values(HANDBOOK_QUESTIONS)
const CROSS_RECOMMENDED = Object.values(CROSS_DEPARTMENT_QUESTIONS)

const EVIDENCE_LABEL: Record<string, string> = {
  sufficient: '证据较充分',
  partial: '证据部分充分',
  insufficient: '证据不足',
}

const EVIDENCE_TAG: Record<string, 'success' | 'warning' | 'danger'> = {
  sufficient: 'success',
  partial: 'warning',
  insufficient: 'danger',
}

/** 节点执行状态 → 标签样式与文案 */
const RUN_TAG: Record<string, 'success' | 'warning' | 'info' | 'danger'> = {
  succeeded: 'success',
  degraded: 'warning',
  skipped: 'info',
  failed: 'danger',
}

const RUN_LABEL: Record<string, string> = {
  succeeded: '完成',
  degraded: '降级',
  skipped: '跳过',
  failed: '失败',
}

/** 智能体标识 → 中文简称（用于「本次由哪些智能体处理」） */
const AGENT_SHORT: Record<string, string> = {
  academic: '教务',
  student_affairs: '学生事务',
  campus_life: '校园生活',
}

/** 核验问题类别 → 标签颜色 */
const CHECK_TAG: Record<string, 'danger' | 'warning'> = {
  error: 'danger',
  warning: 'warning',
}

let streamHandle: qaApi.AskStreamHandle | null = null
const messageBoxRef = ref<HTMLElement | null>(null)

// ------------------------------ 数据加载 ------------------------------

async function loadConversations(resetPage = false) {
  if (resetPage) conversationPage.value = 1
  conversationLoading.value = true
  try {
    const result = await qaApi.fetchConversations({
      page: conversationPage.value,
      page_size: 20,
    })
    conversations.value = result.items
    conversationTotal.value = result.meta.total
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '加载会话失败')
  } finally {
    conversationLoading.value = false
  }
}

async function openConversation(item: ConversationItem) {
  await openConversationById(item.id)
}

/** 按会话 ID 打开（历史会话页跳转进来时使用，此时列表里可能没有这一条） */
async function openConversationById(conversationId: number) {
  activeConversationId.value = conversationId
  activeResult.value = null
  activeCitation.value = null
  feedbackState.value = null
  batchLoading.value = true
  try {
    const messages = await qaApi.fetchConversationMessages(conversationId)
    turns.value = messages.map((message) => ({
      role: message.role,
      content: message.content,
      structured: null,
      messageId: message.id,
    }))
    // 用最后一条助手消息的问答结果填充右侧面板
    const lastAssistant = [...messages].reverse().find((item) => item.role === 'assistant')
    if (lastAssistant) {
      const restored = recordFromMessage(lastAssistant)
      if (restored) {
        const index = turns.value.findIndex((turn) => turn.messageId === lastAssistant.id)
        if (index >= 0) turns.value[index].structured = restored
        activeResult.value = restored
      }
    }
    scrollToBottom()
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '加载会话内容失败')
    activeConversationId.value = null
    turns.value = []
  } finally {
    batchLoading.value = false
  }
}

/**
 * 历史消息的问答结果没有单独的查询接口，
 * 这里从消息的结构化字段与协同记录还原出可展示的结果；
 * 旧记录（阶段 4 之前）缺少这些字段时返回 null，由界面降级展示。
 */
function recordFromMessage(message: qaApi.ConversationMessage): AskResult | null {
  const structured = message.structured_content as Record<string, unknown> | null
  if (!structured) return null

  const route = (message.route ?? (structured.route as AskResult['route'])) ?? null
  const verification = (structured.verification as AskResult['verification']) ?? null
  const runs = (message.agent_runs ?? (structured.agent_runs as AskResult['agent_runs'])) ?? []

  return {
    run_id: (structured.run_id as string) ?? '',
    conversation_id: activeConversationId.value ?? 0,
    qa_record_id: message.qa_record_id ?? 0,
    message_id: message.id,
    question: '',
    answer: message.content,
    answer_status:
      (structured.degraded as boolean) === true ? 'failed' : ('answered' as AskResult['answer_status']),
    evidence_status: (structured.evidence_status as AskResult['evidence_status']) ?? 'insufficient',
    evidence_note: '',
    risk_level: (message.risk_level as AskResult['risk_level']) ?? 'low',
    risk_notice: (structured.risk_notice as string) ?? '',
    sections: {
      conclusion: (structured.conclusion as string) ?? '',
      conditions: (structured.conditions as string) ?? '',
      steps: (structured.steps as string) ?? '',
      materials: (structured.materials as string) ?? '',
      time_place: (structured.time_place as string) ?? '',
      risks: (structured.risks as string) ?? '',
    },
    citations: [],
    domains: (structured.domains as string[]) ?? [],
    primary_domain: null,
    is_multi_domain: (structured.is_cross_domain as boolean) ?? false,
    normalized_query: '',
    rewrite_queries: [],
    retrieval_ms: 0,
    generation_ms: 0,
    total_ms: 0,
    llm_calls: 0,
    prompt_tokens: 0,
    completion_tokens: 0,
    model_name: '',
    degraded: (structured.degraded as boolean) ?? false,
    disclaimer: appStore.disclaimer || '请以学校最新正式通知为准。',
    route: route ?? {
      domains: [],
      primary_domain: null,
      is_cross_domain: false,
      complexity: 'simple',
      risk_level: 'low',
      agents: [],
      plans: [],
      source: 'rule',
      confidence: 0,
      reason: '',
      fallback_used: false,
      elapsed_ms: 0,
    },
    verification: verification ?? {
      passed: message.verify_passed ?? null,
      method: 'rule',
      issues: [],
      issue_count: 0,
      cited_count: 0,
      citation_count: 0,
      newest_published_at: 0,
      elapsed_ms: 0,
      note: '',
    },
    agent_runs: runs,
    fast_path: (structured.fast_path as boolean) ?? true,
    verify_ms: 0,
    step_count: 0,
    degraded_reasons: [],
  }
}

function startNewConversation() {
  streamHandle?.abort()
  streamHandle = null
  activeConversationId.value = null
  turns.value = []
  activeResult.value = null
  activeCitation.value = null
  asking.value = false
  statusStage.value = ''
  statusMessage.value = ''
  processingSteps.value = []
  expandedTraces.value = []
}

async function renameConversation(item: ConversationItem) {
  try {
    const { value } = await ElMessageBox.prompt('请输入新的会话标题', '重命名会话', {
      inputValue: item.title,
      inputValidator: (text: string) => (text && text.trim() ? true : '标题不能为空'),
      confirmButtonText: '保存',
      cancelButtonText: '取消',
    })
    await qaApi.renameConversation(item.id, value.trim())
    ElMessage.success('会话已重命名')
    await loadConversations()
  } catch (error) {
    if (error === 'cancel' || error === 'close') return
    ElMessage.error(error instanceof ApiError ? error.message : '重命名失败')
  }
}

async function removeConversation(item: ConversationItem) {
  try {
    await ElMessageBox.confirm(`删除会话「${item.title}」后不可恢复，是否继续？`, '删除会话', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await qaApi.deleteConversation(item.id)
    ElMessage.success('会话已删除')
    if (activeConversationId.value === item.id) startNewConversation()
    await loadConversations()
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '删除失败')
  }
}

// ------------------------------ 提问 ------------------------------

function fillQuestion(text: string) {
  question.value = text
}

function scrollToBottom() {
  void nextTick(() => {
    if (messageBoxRef.value) {
      messageBoxRef.value.scrollTop = messageBoxRef.value.scrollHeight
    }
  })
}

async function submitQuestion() {
  const text = question.value.trim()
  if (!text) {
    ElMessage.warning('请输入问题')
    return
  }
  if (asking.value) {
    ElMessage.warning('正在生成回答，请稍候或点击停止')
    return
  }

  turns.value.push({ role: 'user', content: text })
  const assistantTurn = reactive<ChatTurn>({ role: 'assistant', content: '', streaming: true, traceEvents: [] })
  turns.value.push(assistantTurn)
  question.value = ''
  asking.value = true
  statusStage.value = '正在识别问题'
  statusMessage.value = ''
  processingSteps.value = []
  expandedTraces.value = []
  activeResult.value = null
  activeCitation.value = null
  scrollToBottom()

  streamHandle = qaApi.askStream(
    {
      question: text,
      conversation_id: activeConversationId.value,
      use_llm_rewrite: true,
      use_agents: true,
    },
    {
      onStatus: (payload) => {
        statusStage.value = payload.stage
        statusMessage.value = payload.message ?? ''
        // 只保留「系统正在做什么」的阶段文案，相同阶段不重复堆叠
        const step: StatusStep = {
          stage: payload.stage,
          label: payload.label ?? '',
          detail: payload.detail ?? '',
        }
        const last = processingSteps.value[processingSteps.value.length - 1]
        if (!last || last.stage !== step.stage || last.detail !== step.detail) {
          processingSteps.value.push(step)
        }
        scrollToBottom()
      },
      onChunk: (content) => {
        assistantTurn.content += content
        scrollToBottom()
      },
      onTrace: (event) => {
        assistantTurn.runId = event.run_id
        if (!assistantTurn.traceEvents?.some((item) => item.sequence === event.sequence)) {
          assistantTurn.traceEvents?.push(event)
        }
        scrollToBottom()
      },
      onFinal: (result) => {
        assistantTurn.streaming = false
        assistantTurn.structured = result
        assistantTurn.messageId = result.message_id ?? undefined
        assistantTurn.runId = result.run_id
        // 最终以服务端返回的完整回答为准
        assistantTurn.content = result.answer
        activeResult.value = result
        activeCitation.value = result.citations.find((item) => item.cited) ?? result.citations[0] ?? null
        activeConversationId.value = result.conversation_id
        asking.value = false
        statusStage.value = ''
        statusMessage.value = ''
        processingSteps.value = []
        scrollToBottom()
        void loadConversations()
      },
      onError: (error) => {
        assistantTurn.streaming = false
        assistantTurn.error = error.message
        asking.value = false
        statusStage.value = ''
        statusMessage.value = ''
      },
    },
  )

  await streamHandle.done
  if (asking.value) {
    // 流意外结束（未收到 final 也未收到 error）
    assistantTurn.streaming = false
    asking.value = false
  }
}

function stopGeneration() {
  streamHandle?.abort()
  streamHandle = null
  asking.value = false
  statusStage.value = ''
  processingSteps.value = []
  const last = turns.value[turns.value.length - 1]
  if (last && last.role === 'assistant') {
    last.streaming = false
    if (!last.content) last.error = '已停止生成'
  }
}

async function sendFeedback(rating: 'like' | 'dislike') {
  const recordId = activeResult.value?.qa_record_id
  if (!recordId) return
  try {
    await qaApi.submitFeedback(recordId, { rating })
    feedbackState.value = rating
    ElMessage.success(rating === 'like' ? '感谢你的反馈' : '已记录，我们会改进')
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '反馈提交失败')
  }
}

/** 点踩原因选项：统一取自共享字典，保证与管理端筛选编码一致 */
const DISLIKE_REASONS = FEEDBACK_REASONS

// ------------------------------ 用户反馈 ------------------------------

const feedbackState = ref<'like' | 'dislike' | null>(null)
const feedbackDialogVisible = ref(false)
const feedbackReason = ref('')
const feedbackComment = ref('')
const feedbackSubmitting = ref(false)

function openDislikeDialog() {
  feedbackReason.value = ''
  feedbackComment.value = ''
  feedbackDialogVisible.value = true
}

const feedbackCommentRequired = computed(() => feedbackReason.value === 'other')

async function submitDislike() {
  const recordId = activeResult.value?.qa_record_id
  if (!recordId) return
  if (!feedbackReason.value) {
    ElMessage.warning('请选择反馈原因')
    return
  }
  if (feedbackCommentRequired.value && !feedbackComment.value.trim()) {
    ElMessage.warning('选择「其他原因」时请补充说明')
    return
  }
  feedbackSubmitting.value = true
  try {
    await qaApi.submitFeedback(recordId, {
      rating: 'dislike',
      reason_code: feedbackReason.value,
      comment: feedbackComment.value.trim() || null,
    })
    feedbackState.value = 'dislike'
    feedbackDialogVisible.value = false
    ElMessage.success('反馈已提交，管理员会在后台跟进')
  } catch (error) {
    ElMessage.error(error instanceof ApiError ? error.message : '反馈提交失败')
  } finally {
    feedbackSubmitting.value = false
  }
}

// ------------------------------ 展示辅助 ------------------------------

function formatTime(value: string | null): string {
  if (!value) return ''
  return value.replace('T', ' ').slice(5, 16)
}

/** 优先展示结构化结论；旧消息回退到原文，避免遗漏无法解析的回答。 */
function displayAnswer(turn: ChatTurn): string {
  const conclusion = turn.structured?.sections?.conclusion?.trim()
  const text = conclusion || turn.content || ''
  const section = text.match(/(?:^|\n)\s*\\?#{1,6}\s*结论\s*[:：]?\s*([\s\S]*?)(?=\n\s*\\?#{1,6}\s|$)/)
  return (section?.[1] || text)
    .replace(/^\s*\\?#{1,6}\s*结论\s*[:：]?\s*/, '')
    .replace(/(^|\n)\s*\\?#{1,6}\s*/g, '$1')
    .replace(/\*\*(.*?)\*\*/gs, '$1')
    .trim()
}

const hasConversation = computed(() => turns.value.length > 0)
const disclaimer = computed(
  () => activeResult.value?.disclaimer || appStore.disclaimer || '请以学校最新正式通知为准。',
)

/** 本次回答由哪些智能体参与处理（用于顶部提示，便于学生了解处理范围） */
const usedAgents = computed(() => {
  const agents = activeResult.value?.route?.agents ?? []
  if (!agents.length) return '相关事务'
  return agents.map((item) => AGENT_SHORT[item] ?? item).join(' + ')
})

/** 核验结论中需要提示学生的问题（error 级别排在前面） */
const verifyIssues = computed(() => {
  const issues = activeResult.value?.verification?.issues ?? []
  const rank = (severity: string) => (severity === 'error' ? 0 : 1)
  return [...issues].sort((a, b) => rank(a.severity) - rank(b.severity))
})

const verifyPassed = computed(() => activeResult.value?.verification?.passed ?? null)

onMounted(async () => {
  await loadConversations()
  try {
    serviceInfo.value = await qaApi.fetchServiceInfo()
  } catch {
    serviceInfo.value = null
  }
  // 历史会话页跳转：直接打开指定会话
  const targetConversation = Number(route.query.conversation ?? 0)
  // 首页跳转带上问题：自动填入并直接提问
  const preset = route.query.q as string | undefined

  if (targetConversation) {
    await openConversationById(targetConversation)
    void router.replace({ name: 'qa' })
    return
  }
  if (preset) {
    question.value = preset
    void router.replace({ name: 'qa' })
  }
})

onUnmounted(() => {
  streamHandle?.abort()
})
</script>

<template>
  <div class="qa">
    <div class="disclaimer-bar qa__disclaimer">
      <strong>请以学校最新正式通知为准：</strong>
      <span>{{ disclaimer }}</span>
    </div>

    <div class="qa__layout">
      <!-- 左：历史会话 -->
      <aside class="panel qa__aside-left">
        <div class="panel__header">
          <h2>历史会话</h2>
          <el-button size="small" type="primary" plain @click="startNewConversation">新建</el-button>
        </div>

        <div v-loading="conversationLoading" class="qa__conversations">
          <el-empty
            v-if="!conversations.length"
            description="暂无历史会话"
            :image-size="60"
          />
          <div
            v-for="item in conversations"
            :key="item.id"
            class="qa__conversation"
            :class="{ 'is-active': item.id === activeConversationId }"
            @click="openConversation(item)"
          >
            <div class="qa__conversation-main">
              <div class="qa__conversation-title">{{ item.title }}</div>
              <div class="qa__conversation-meta">
                {{ item.message_count }} 条 · {{ formatTime(item.last_message_at || item.created_at) }}
              </div>
            </div>
            <div class="qa__conversation-actions" @click.stop>
              <el-button size="small" text @click="renameConversation(item)">改名</el-button>
              <el-button size="small" text type="danger" @click="removeConversation(item)">
                删除
              </el-button>
            </div>
          </div>
        </div>

        <div v-if="conversationTotal > 20" class="qa__conversation-pager">
          <el-pagination
            v-model:current-page="conversationPage"
            :page-size="20"
            :total="conversationTotal"
            layout="prev, pager, next"
            small
            @current-change="loadConversations()"
          />
        </div>
      </aside>

      <!-- 中：问答区 -->
      <section class="panel qa__center">
        <div class="panel__header">
          <h2>事务问答工作台</h2>
          <span class="text-small text-secondary">
            <template v-if="asking && statusStage">
              <span class="qa__stage-dot" />
              {{ userStore.isAdmin ? statusStage : '正在整理回答' }}<template v-if="userStore.isAdmin && statusMessage"> · {{ statusMessage }}</template>
            </template>
            <template v-else-if="userStore.isAdmin && serviceInfo">
              模型 {{ serviceInfo.llm_model }} · 检索 Top-{{ serviceInfo.retrieval_final_top_k }} ·
              {{ serviceInfo.agents.length }} 个专业智能体
            </template>
            <template v-else>回答会标注来源，并按问题需要补充办事信息</template>
          </span>
        </div>

        <div ref="messageBoxRef" v-loading="batchLoading" class="qa__messages">
          <!-- 空状态：展示常用事务分类与推荐问题 -->
          <div v-if="!hasConversation" class="qa__empty">
            <p class="qa__empty-title">请输入校园事务相关问题，或从下面的常用问题开始</p>
            <p class="qa__recommend-title">单领域问题</p>
            <ul class="qa__recommend">
              <li v-for="item in RECOMMENDED" :key="item">
                <a href="javascript:void(0)" @click="fillQuestion(item)">{{ item }}</a>
              </li>
            </ul>
            <p class="qa__recommend-title">跨部门问题</p>
            <ul class="qa__recommend">
              <li v-for="item in CROSS_RECOMMENDED" :key="item">
                <a href="javascript:void(0)" @click="fillQuestion(item)">{{ item }}</a>
              </li>
            </ul>
            <p class="text-small text-secondary">
              系统只依据校内已审核的公开资料回答；涉及个人成绩、处分、资助资格与审批结果时，
              不替代学校作出决定。
            </p>
          </div>

          <!-- 对话消息 -->
          <div
            v-for="(turn, index) in turns"
            :key="index"
            class="qa__turn"
            :class="turn.role === 'user' ? 'qa__turn--user' : 'qa__turn--assistant'"
          >
            <div class="qa__turn-head">
              <span class="qa__turn-role">{{ turn.role === 'user' ? '我' : '校园事务助手' }}</span>
              <el-tag
                v-if="userStore.isAdmin && turn.structured"
                size="small"
                effect="plain"
                :type="EVIDENCE_TAG[turn.structured.evidence_status] ?? 'info'"
              >
                {{ EVIDENCE_LABEL[turn.structured.evidence_status] ?? turn.structured.evidence_status }}
              </el-tag>
              <el-tag
                v-if="turn.structured?.degraded"
                size="small"
                type="warning"
                effect="plain"
              >
                模型不可用，已返回资料原文
              </el-tag>
              <el-tag
                v-if="userStore.isAdmin && turn.structured?.is_multi_domain"
                size="small"
                type="info"
                effect="plain"
              >
                跨领域协同
              </el-tag>
              <el-tag
                v-else-if="userStore.isAdmin && turn.structured"
                size="small"
                type="info"
                effect="plain"
              >
                单一领域处理
              </el-tag>
              <el-tag
                v-if="userStore.isAdmin && turn.structured?.verification?.passed === false"
                size="small"
                type="danger"
                effect="plain"
              >
                核验发现待确认项
              </el-tag>
              <el-tag
                v-else-if="userStore.isAdmin && turn.structured?.verification?.passed === true"
                size="small"
                type="success"
                effect="plain"
              >
                核验通过
              </el-tag>
            </div>

            <div class="qa__turn-body">
              <template v-if="turn.role === 'user'">
                <span class="qa__user-text">{{ turn.content }}</span>
              </template>

              <template v-else>
                <el-alert
                  v-if="turn.error"
                  type="error"
                  :closable="false"
                  show-icon
                  :title="turn.error"
                />
                <pre v-else-if="!turn.streaming" class="qa__answer">{{ displayAnswer(turn) }}</pre>
                <!-- 实时处理状态：只显示系统正在做什么，例如「正在检索教务资料」 -->
                <div v-if="turn.streaming" class="qa__streaming">
                  <span class="qa__dot" />
                  <span>{{ userStore.isAdmin ? (statusStage || '正在生成回答') : '正在查找资料并整理回答' }}</span>
                </div>
                <ol v-if="userStore.isAdmin && turn.streaming && !turn.traceEvents?.length && processingSteps.length > 1" class="qa__steps">
                  <li v-for="(step, stepIndex) in processingSteps" :key="stepIndex">
                    <span class="qa__steps-stage">{{ step.stage }}</span>
                    <span v-if="step.label" class="qa__steps-node">{{ step.label }}</span>
                    <span v-if="step.detail" class="qa__steps-detail">{{ step.detail }}</span>
                  </li>
                </ol>
                <QaTraceFlow
                  v-if="userStore.isAdmin && turn.streaming && turn.traceEvents?.length"
                  class="qa__live-trace"
                  :events="turn.traceEvents"
                />
                <div v-if="userStore.isAdmin && !turn.streaming && !turn.structured && turn.runId" class="qa__trace">
                  <el-button size="small" text type="primary" @click="toggleTrace(index)">
                    {{ expandedTraces.includes(index) ? '收起执行轨迹' : '重新读取执行轨迹' }}
                  </el-button>
                  <QaTraceFlow
                    v-if="expandedTraces.includes(index) && turn.traceEvents?.length"
                    :events="turn.traceEvents"
                  />
                </div>
              </template>
            </div>

            <!-- 助手回答的来源、协同轨迹与操作 -->
            <div v-if="turn.role === 'assistant' && turn.structured" class="qa__turn-foot">
              <div v-if="userStore.isAdmin" class="qa__turn-meta">
                <span v-if="turn.structured.citations.length">
                  引用 {{ turn.structured.citations.length }} 条资料
                  （其中
                  {{ turn.structured.citations.filter((item) => item.cited).length }} 条被直接引用）
                </span>
                <span>检索 {{ turn.structured.retrieval_ms }} ms</span>
                <span>生成 {{ turn.structured.generation_ms }} ms</span>
                <span v-if="turn.structured.verify_ms">核验 {{ turn.structured.verify_ms }} ms</span>
                <span v-if="turn.structured.step_count">
                  共 {{ turn.structured.step_count }} 步 / 模型调用 {{ turn.structured.llm_calls }} 次
                </span>
              </div>

              <!-- 核验发现的问题：只列出结论与对应证据编号，不含推理过程 -->
              <!-- 处理轨迹：默认收起，展开可查看每个节点的状态、耗时与检索到的资料 -->
              <div v-if="userStore.isAdmin && (turn.runId || turn.structured.run_id || turn.traceEvents?.length || (turn.structured.agent_runs ?? []).length || turn.structured.verification?.issues?.length)" class="qa__trace">
                <el-button size="small" text type="primary" @click="toggleTrace(index)">
                  {{ expandedTraces.includes(index) ? '收起处理过程' : '查看处理过程' }}
                </el-button>
                <div v-if="expandedTraces.includes(index)" class="qa__trace-body">
                  <ul v-if="turn.structured.verification?.issues?.length" class="qa__verify-issues">
                    <li v-for="(issue, issueIndex) in turn.structured.verification.issues" :key="issueIndex">
                      <el-tag size="small" effect="plain" :type="CHECK_TAG[issue.severity] ?? 'warning'">{{ issue.check_label }}</el-tag>
                      <span>{{ issue.message }}</span>
                    </li>
                  </ul>
                  <QaTraceFlow
                    v-if="turn.traceEvents?.length"
                    :events="turn.traceEvents"
                    :citations="turn.structured.citations"
                  />
                  <p v-else-if="turn.runId || turn.structured.run_id" class="qa__trace-empty">
                    暂无已记录的执行事件
                  </p>
                  <template v-else>
                  <table class="qa__trace-table">
                    <thead>
                      <tr>
                        <th>处理环节</th>
                        <th>状态</th>
                        <th>耗时</th>
                        <th>检索资料</th>
                        <th>说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(run, runIndex) in turn.structured.agent_runs" :key="runIndex">
                        <td>{{ run.label }}</td>
                        <td>
                          <el-tag size="small" effect="plain" :type="RUN_TAG[run.status] ?? 'info'">
                            {{ RUN_LABEL[run.status] ?? run.status }}
                          </el-tag>
                        </td>
                        <td>{{ run.elapsed_ms }} ms</td>
                        <td>{{ run.document_count }} 条</td>
                        <td class="qa__trace-detail">{{ run.detail }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-if="turn.structured.route?.reason" class="qa__trace-route">
                    路由依据：{{ turn.structured.route.reason }}
                    <template v-if="turn.structured.route.fallback_used">（已启用兜底路由）</template>
                  </div>
                  </template>
                </div>
              </div>

              <div v-if="turn.structured.risk_notice" class="qa__risk-notice">
                {{ turn.structured.risk_notice }}
              </div>
            </div>
          </div>
        </div>

        <div class="qa__composer">
          <el-input
            v-model="question"
            type="textarea"
            :rows="3"
            resize="none"
            maxlength="500"
            show-word-limit
            :disabled="asking"
            placeholder="请输入校园事务相关问题，例如：本学期重修报名的时间和办理步骤"
            @keydown.enter.exact.prevent="submitQuestion"
          />
          <div class="qa__composer-actions">
            <span class="text-small text-secondary">
              <template v-if="asking">
                {{ userStore.isAdmin ? statusStage : '正在整理回答' }}<template v-if="userStore.isAdmin && statusMessage"> · {{ statusMessage }}</template>
              </template>
              <template v-else>Enter 提交，Shift+Enter 换行</template>
            </span>
            <div>
              <el-button v-if="asking" @click="stopGeneration">停止生成</el-button>
              <el-button type="primary" :loading="asking" @click="submitQuestion">
                提交问题
              </el-button>
            </div>
          </div>
        </div>
      </section>

      <!-- 右：引用资料与办理信息 -->
      <aside class="panel qa__aside-right">
        <div class="panel__header">
          <h2>引用资料与办理信息</h2>
          <el-button
            v-if="activeResult"
            size="small"
            text
            @click="sendFeedback('like')"
          >
            有帮助
          </el-button>
        </div>

        <div class="qa__aside-body">
          <el-empty
            v-if="!activeResult"
            description="提交问题后，这里会展示来源及相关办事信息"
            :image-size="60"
          />

          <template v-else>
            <el-alert
              v-if="activeResult.evidence_note && activeResult.evidence_status !== 'sufficient'"
              type="warning"
              :closable="false"
              show-icon
              :title="activeResult.evidence_note"
              class="qa__aside-alert"
            />

            <!-- 处理范围与核验结论：让学生知道答案由谁处理、核验是否通过 -->
            <div class="qa__aside-block">
              <div class="section-title">处理范围</div>
              <p class="qa__aside-text">{{ usedAgents }}</p>
              <p v-if="userStore.isAdmin" class="qa__aside-note">
                核验结论：
                <template v-if="verifyPassed === true">通过（{{ activeResult.verification.method }}）</template>
                <template v-else-if="verifyPassed === false">
                  发现问题 {{ verifyIssues.length }} 项，请核对下方提示
                </template>
                <template v-else>因处理预算限制未执行</template>
              </p>
            </div>

            <div class="qa__aside-block">
              <div class="section-title">资料来源（{{ activeResult.citations.length }}）</div>
              <div
                v-for="citation in activeResult.citations"
                :key="citation.index"
                class="qa__citation"
                :class="{ 'is-cited': citation.cited, 'is-active': activeCitation?.index === citation.index }"
                @click="activeCitation = citation"
              >
                <div class="qa__citation-head">
                  <span class="qa__citation-index">[{{ citation.index }}]</span>
                  <span class="qa__citation-title">{{ citation.title }}</span>
                  <el-tag v-if="citation.cited" size="small" type="success" effect="plain">已引用</el-tag>
                </div>
                <div class="qa__citation-meta">
                  <span v-if="citation.department">{{ citation.department }}</span>
                  <span v-if="citation.heading">{{ citation.heading }}</span>
                  <span v-if="citation.page_number">第 {{ citation.page_number }} 页</span>
                  <span>{{ citation.published_text }}</span>
                  <span v-if="citation.version">版本 {{ citation.version }}</span>
                </div>
                <div class="qa__citation-excerpt">{{ citation.excerpt }}</div>
                <a
                  v-if="citation.source_url"
                  :href="citation.source_url"
                  target="_blank"
                  rel="noreferrer"
                  class="qa__citation-link"
                >
                  查看原文
                </a>
              </div>
            </div>

            <div class="qa__aside-actions">
              <template v-if="feedbackState">
                <span class="qa__feedback-done">
                  已反馈：{{ feedbackState === 'like' ? '回答有帮助' : '回答待改进' }}
                </span>
                <el-button size="small" text @click="feedbackState = null">重新反馈</el-button>
              </template>
              <template v-else>
                <el-button size="small" @click="sendFeedback('like')">回答有帮助</el-button>
                <el-button size="small" @click="openDislikeDialog">回答有问题</el-button>
              </template>
            </div>
          </template>
        </div>
      </aside>
    </div>

    <!-- 点踩原因：原因分类用于管理端定位检索/生成问题 -->
    <el-dialog
      v-model="feedbackDialogVisible"
      title="反馈回答问题"
      width="440px"
      append-to-body
    >
      <p class="qa__feedback-hint">
        请选择问题类型。反馈会进入管理端跟进列表，用于改进资料与回答质量。
      </p>
      <el-form label-width="72px" label-position="left">
        <el-form-item label="问题类型" required>
          <el-radio-group v-model="feedbackReason">
            <el-radio v-for="item in DISLIKE_REASONS" :key="item.code" :value="item.code">
              {{ item.label }}
            </el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="补充说明">
          <el-input
            v-model="feedbackComment"
            type="textarea"
            :rows="3"
            maxlength="200"
            show-word-limit
            placeholder="可填写具体哪里不准确，便于核查"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button size="small" @click="feedbackDialogVisible = false">取消</el-button>
        <el-button size="small" type="primary" :loading="feedbackSubmitting" @click="submitDislike">
          提交反馈
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped lang="scss">
.qa {
  display: flex;
  flex-direction: column;
  gap: var(--space-md);
  height: calc(100vh - var(--layout-header-height) - 90px);
  min-height: 560px;
}

.qa__layout {
  display: grid;
  grid-template-columns: 250px minmax(0, 1fr) 340px;
  gap: var(--space-md);
  flex: 1;
  min-height: 0;
}

.qa__feedback-done {
  margin-right: var(--space-sm);
  font-size: 13px;
  color: var(--c-success);
}

.qa__feedback-hint {
  margin: 0 0 var(--space-md);
  font-size: 13px;
  color: var(--c-text-secondary);
}

@media (max-width: 1180px) {
  .qa {
    height: auto;
    min-height: 0;
  }

  .qa__layout {
    grid-template-columns: 1fr;
    gap: var(--space-md);
  }

  .qa__aside-left,
  .qa__center,
  .qa__aside-right {
    max-height: none;
  }

  .qa__conversations {
    max-height: 260px;
  }

  .qa__messages {
    max-height: 62vh;
  }

  .qa__aside-body {
    max-height: none;
  }
}

@media (max-width: 900px) {
  .qa__messages {
    padding: var(--space-md);
  }

  .qa__conversation-actions {
    display: block;
  }
}

.qa__aside-left,
.qa__center,
.qa__aside-right {
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.qa__center {
  min-width: 0;
}

// ---- 会话列表 ----
.qa__conversations {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-sm);
}

.qa__conversation {
  padding: 8px 10px;
  margin-bottom: 6px;
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
  cursor: pointer;

  &:hover {
    border-color: var(--c-primary-border);
    background: var(--c-bg-subtle);
  }

  &.is-active {
    border-color: var(--c-primary);
    background: var(--c-primary-light);
  }
}

.qa__conversation-title {
  font-size: 13.5px;
  line-height: 1.4;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.qa__conversation-meta {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--c-text-secondary);
}

.qa__conversation-actions {
  display: none;
  margin-top: 4px;
}

.qa__conversation:hover .qa__conversation-actions {
  display: block;
}

.qa__conversation-pager {
  padding: var(--space-sm);
  border-top: 1px solid var(--c-border);
  text-align: center;
}

// ---- 消息区 ----
.qa__messages {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-lg);
}

.qa__empty-title {
  margin: 0 0 var(--space-md);
  font-size: 14px;
  color: var(--c-text-regular);
}

.qa__recommend-title {
  margin: var(--space-md) 0 var(--space-xs);
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-primary);
}

.qa__recommend {
  margin: 0 0 var(--space-md);
  padding: 0;
  list-style: none;

  li {
    padding: 5px 0 5px 14px;
    position: relative;
    font-size: 13.5px;

    &::before {
      content: '';
      position: absolute;
      top: 13px;
      left: 2px;
      width: 4px;
      height: 4px;
      background: var(--c-primary-border);
      border-radius: 50%;
    }
  }
}

.qa__turn {
  margin-bottom: var(--space-lg);
}

.qa__turn-head {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  margin-bottom: 4px;
}

.qa__turn-role {
  font-size: 13px;
  font-weight: 600;
  color: var(--c-primary);
}

.qa__turn--user .qa__turn-role {
  color: var(--c-text-secondary);
}

.qa__turn-body {
  font-size: 14px;
}

.qa__user-text {
  display: inline-block;
  padding: 6px 12px;
  background: var(--c-primary-light);
  border: 1px solid var(--c-primary-border);
  border-radius: var(--radius-base);
  white-space: pre-wrap;
}

.qa__answer {
  margin: 0;
  padding: var(--space-md);
  font-family: inherit;
  font-size: 14px;
  line-height: 1.75;
  white-space: pre-wrap;
  word-break: break-word;
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-left: 3px solid var(--c-primary);
  border-radius: var(--radius-base);
}

.qa__streaming {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  font-size: 12.5px;
  color: var(--c-text-secondary);
}

.qa__dot {
  width: 6px;
  height: 6px;
  background: var(--c-primary);
  border-radius: 50%;
  animation: qa-pulse 1.2s ease-in-out infinite;
}

.qa__stage-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 6px;
  vertical-align: middle;
  background: var(--c-primary);
  border-radius: 50%;
  animation: qa-pulse 1.2s ease-in-out infinite;
}

// ---- 实时处理步骤（阶段 5）----
.qa__steps {
  margin: 8px 0 0;
  padding: 8px 12px 8px 28px;
  font-size: 12.5px;
  line-height: 1.9;
  color: var(--c-text-regular);
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);

  li::marker {
    color: var(--c-primary-border);
  }
}

.qa__steps-stage {
  color: var(--c-text-regular);
}

.qa__steps-node {
  margin-left: 8px;
  padding: 1px 6px;
  font-size: 11.5px;
  color: var(--c-primary);
  background: var(--c-primary-light);
  border: 1px solid var(--c-primary-border);
  border-radius: var(--radius-sm);
}

.qa__steps-detail {
  margin-left: 8px;
  color: var(--c-text-secondary);
}

// ---- 核验发现（阶段 5）----
.qa__verify-issues,
.qa__aside-issues {
  margin: 6px 0 0;
  padding: 0;
  list-style: none;

  li {
    display: flex;
    align-items: flex-start;
    gap: 6px;
    padding: 4px 0;
    font-size: 12.5px;
    line-height: 1.65;
    color: var(--c-text-regular);
  }
}

// ---- 处理轨迹（阶段 5）----
.qa__trace {
  margin-top: 6px;
}

.qa__trace-body {
  margin-top: 4px;
  padding: var(--space-sm) var(--space-md);
  background: var(--c-bg-subtle);
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
}

.qa__trace-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;

  th,
  td {
    padding: 5px 8px;
    text-align: left;
    vertical-align: top;
    border-bottom: 1px solid var(--c-border);
  }

  th {
    font-weight: 600;
    color: var(--c-text-secondary);
    background: var(--c-bg-subtle);
  }

  tr:last-child td {
    border-bottom: none;
  }
}

.qa__trace-detail {
  color: var(--c-text-secondary);
}

.qa__trace-route {
  margin-top: 6px;
  font-size: 12px;
  color: var(--c-text-secondary);
}

@keyframes qa-pulse {
  0%,
  100% {
    opacity: 0.3;
  }
  50% {
    opacity: 1;
  }
}

.qa__turn-foot {
  margin-top: 6px;
}

.qa__turn-meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-md);
  font-size: 12px;
  color: var(--c-text-secondary);
}

.qa__risk-notice {
  margin-top: 6px;
  padding: 6px 10px;
  font-size: 12.5px;
  color: #6b5320;
  background: var(--c-warning-bg);
  border: 1px solid #f0dcb8;
  border-radius: var(--radius-sm);
}

// ---- 输入区 ----
.qa__composer {
  padding: var(--space-md) var(--space-lg) var(--space-lg);
  border-top: 1px solid var(--c-border);
  background: var(--c-bg-subtle);
  border-radius: 0 0 var(--radius-md) var(--radius-md);
}

.qa__composer-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: var(--space-sm);
}

// ---- 引用面板 ----
.qa__aside-body {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-md) var(--space-lg) var(--space-lg);
}

.qa__aside-alert {
  margin-bottom: var(--space-md);
}

.qa__aside-block {
  margin-bottom: var(--space-lg);
}

.qa__aside-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
}

.qa__aside-note {
  margin: 6px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--c-text-secondary);
}

.qa__citation {
  padding: 8px 10px;
  margin-bottom: 8px;
  border: 1px solid var(--c-border);
  border-radius: var(--radius-base);
  cursor: pointer;

  &:hover {
    border-color: var(--c-primary-border);
  }

  &.is-cited {
    border-left: 3px solid var(--c-success);
  }

  &.is-active {
    background: var(--c-bg-subtle);
    border-color: var(--c-primary);
  }
}

.qa__citation-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.qa__citation-index {
  font-size: 12px;
  font-weight: 600;
  color: var(--c-primary);
}

.qa__citation-title {
  flex: 1;
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.qa__citation-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--c-text-secondary);
}

.qa__citation-excerpt {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--c-text-regular);
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.qa__citation-link {
  display: inline-block;
  margin-top: 4px;
  font-size: 12px;
}

.qa__aside-actions {
  display: flex;
  gap: var(--space-sm);
}

@media (max-width: 1280px) {
  .qa__layout {
    grid-template-columns: 220px minmax(0, 1fr);
  }

  .qa__aside-right {
    display: none;
  }
}
</style>
