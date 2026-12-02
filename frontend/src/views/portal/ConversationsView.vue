<script setup lang="ts">
/**
 * 历史会话。
 *
 * 只展示当前登录用户自己的会话（后端按 user_id 过滤）。
 * 支持关键词检索、真实分页、改名与删除；点击「继续对话」进入问答工作台。
 */
import { ElMessage, ElMessageBox } from 'element-plus'
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { ApiError } from '@/api/http'
import * as qaApi from '@/api/qa'
import type { ConversationItem } from '@/api/qa'
import DataState from '@/components/DataState.vue'
import PageHeader from '@/components/PageHeader.vue'
import PaginationBar from '@/components/PaginationBar.vue'

const router = useRouter()

const items = ref<ConversationItem[]>([])
const loading = ref(true)
const error = ref('')
const keyword = ref('')
const page = ref(1)
const pageSize = ref(20)
const total = ref(0)
const acting = ref<number | null>(null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    const result = await qaApi.fetchConversations({
      page: page.value,
      page_size: pageSize.value,
      keyword: keyword.value.trim() || undefined,
    })
    items.value = result.items
    total.value = result.meta.total
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : '历史会话加载失败'
    items.value = []
    total.value = 0
  } finally {
    loading.value = false
  }
}

function search() {
  page.value = 1
  void load()
}

function reset() {
  keyword.value = ''
  page.value = 1
  void load()
}

function openConversation(item: ConversationItem) {
  void router.push({ name: 'qa', query: { conversation: String(item.id) } })
}

async function rename(item: ConversationItem) {
  try {
    const { value } = await ElMessageBox.prompt('请输入新的会话名称', '会话改名', {
      inputValue: item.title,
      inputValidator: (input: string) => (input.trim() ? true : '名称不能为空'),
      confirmButtonText: '保存',
      cancelButtonText: '取消',
    })
    acting.value = item.id
    await qaApi.renameConversation(item.id, value.trim())
    ElMessage.success('会话名称已更新')
    await load()
  } catch (err) {
    if (err !== 'cancel' && err !== 'close') {
      ElMessage.error(err instanceof ApiError ? err.message : '改名失败')
    }
  } finally {
    acting.value = null
  }
}

async function remove(item: ConversationItem) {
  try {
    await ElMessageBox.confirm(
      `确定删除会话「${item.title}」吗？该会话下的消息与问答记录会一并删除。`,
      '删除会话',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  acting.value = item.id
  try {
    await qaApi.deleteConversation(item.id)
    ElMessage.success('会话已删除')
    // 删除后若当前页已空，回退一页
    if (items.value.length === 1 && page.value > 1) page.value -= 1
    await load()
  } catch (err) {
    ElMessage.error(err instanceof ApiError ? err.message : '删除失败')
  } finally {
    acting.value = null
  }
}

function formatTime(value: string | null): string {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

onMounted(load)
</script>

<template>
  <div class="conversations">
    <PageHeader
      title="历史会话"
      description="这里只显示你自己的提问记录。会话保存了问题、回答与引用来源，可随时继续追问。"
    >
      <template #actions>
        <el-button size="small" type="primary" @click="router.push({ name: 'qa' })">
          开始新提问
        </el-button>
      </template>
    </PageHeader>

    <section class="panel">
      <div class="filter-bar">
        <div class="filter-item">
          <label for="conversation-keyword">关键词</label>
          <el-input
            id="conversation-keyword"
            v-model="keyword"
            size="small"
            clearable
            placeholder="按会话名称筛选"
            style="width: 240px"
            @keyup.enter="search"
          />
        </div>
        <el-button size="small" type="primary" @click="search">查询</el-button>
        <el-button size="small" @click="reset">重置</el-button>
      </div>

      <DataState
        :loading="loading"
        :error="error"
        :empty="!loading && !error && items.length === 0"
        :empty-title="keyword ? '没有匹配的会话' : '还没有历史会话'"
        :empty-hint="
          keyword
            ? '更换关键词，或点击「重置」查看全部会话。'
            : '在事务问答工作台提出第一个问题后，会话会自动保存在这里。'
        "
        min-height="200px"
        @retry="load"
      >
        <template #empty-action>
          <el-button v-if="keyword" size="small" @click="reset">重置筛选</el-button>
          <el-button v-else size="small" type="primary" @click="router.push({ name: 'qa' })">
            去提问
          </el-button>
        </template>

        <div class="table-scroll">
          <table class="conv-table">
            <caption class="visually-hidden">历史会话列表</caption>
            <thead>
              <tr>
                <th scope="col">会话名称</th>
                <th scope="col">主要领域</th>
                <th scope="col" class="is-num">消息数</th>
                <th scope="col">最近消息</th>
                <th scope="col">创建时间</th>
                <th scope="col" class="is-actions">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in items" :key="item.id">
                <td>
                  <button type="button" class="conv-table__title" @click="openConversation(item)">
                    {{ item.title }}
                  </button>
                </td>
                <td>{{ item.category || '—' }}</td>
                <td class="is-num">{{ item.message_count }}</td>
                <td>{{ formatTime(item.last_message_at) }}</td>
                <td>{{ formatTime(item.created_at) }}</td>
                <td class="is-actions">
                  <el-button size="small" text @click="openConversation(item)">继续对话</el-button>
                  <el-button size="small" text :loading="acting === item.id" @click="rename(item)">
                    改名
                  </el-button>
                  <el-button
                    size="small"
                    text
                    type="danger"
                    :loading="acting === item.id"
                    @click="remove(item)"
                  >
                    删除
                  </el-button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </DataState>

      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="total"
        :disabled="loading"
        @update:page="load"
        @update:page-size="search"
      />
    </section>

    <div class="disclaimer-bar">
      <strong>提示：</strong>
      <span>历史会话中的回答同样是当时的检索结果，政策更新后请重新提问，并以学校最新正式通知为准。</span>
    </div>
  </div>
</template>

<style scoped lang="scss">
.conversations {
  display: flex;
  flex-direction: column;
  gap: var(--space-lg);
}

.conv-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;

  th,
  td {
    padding: 9px var(--space-lg);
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

  .is-num {
    text-align: right;
    font-variant-numeric: tabular-nums;
  }

  .is-actions {
    text-align: right;
    white-space: nowrap;
  }
}

.conv-table__title {
  padding: 0;
  font-size: 13px;
  font-family: inherit;
  color: var(--c-primary);
  text-align: left;
  background: none;
  border: none;
  cursor: pointer;

  &:hover {
    text-decoration: underline;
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
