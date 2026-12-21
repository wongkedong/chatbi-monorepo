<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  Archive,
  Pin,
  RotateCcw,
  Search,
  Trash2,
  X,
} from 'lucide-vue-next'
import { api } from '@/api/client'
import type {
  SessionBatchAction,
  SessionRecord,
  SessionStatusFilter,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'changed'): void
}>()

const statusTabs: Array<{ key: SessionStatusFilter; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'active', label: '活跃' },
  { key: 'archived', label: '已归档' },
]

const activeStatus = ref<SessionStatusFilter>('all')
const keyword = ref('')
const sessions = ref<SessionRecord[]>([])
const selectedIds = ref<string[]>([])
const loading = ref(false)
const busy = ref(false)
let searchTimer: ReturnType<typeof setTimeout> | null = null

const selectedSet = computed(() => new Set(selectedIds.value))
const currentIds = computed(() => sessions.value.map((item) => item.session_id))
const allSelected = computed(
  () =>
    currentIds.value.length > 0 &&
    currentIds.value.every((id) => selectedSet.value.has(id)),
)
const partiallySelected = computed(
  () => selectedIds.value.length > 0 && !allSelected.value,
)

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

async function loadList(): Promise<void> {
  if (!props.open) return
  loading.value = true
  try {
    const data = await api.listSessions({
      status: activeStatus.value,
      q: keyword.value.trim() || undefined,
      limit: 200,
      offset: 0,
    })
    sessions.value = Array.isArray(data) ? data : []
    const validIds = new Set(currentIds.value)
    selectedIds.value = selectedIds.value.filter((id) => validIds.has(id))
  } catch (error) {
    showToast(
      `加载会话列表失败：${error instanceof Error ? error.message : String(error)}`,
      'error',
    )
  } finally {
    loading.value = false
  }
}

function scheduleSearch(): void {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    searchTimer = null
    void loadList()
  }, 280)
}

function toggleOne(sessionId: string): void {
  if (busy.value) return
  if (selectedSet.value.has(sessionId)) {
    selectedIds.value = selectedIds.value.filter((id) => id !== sessionId)
  } else {
    selectedIds.value = [...selectedIds.value, sessionId]
  }
}

function toggleSelectAll(): void {
  if (busy.value) return
  if (allSelected.value) {
    const current = new Set(currentIds.value)
    selectedIds.value = selectedIds.value.filter((id) => !current.has(id))
  } else {
    const merged = new Set([...selectedIds.value, ...currentIds.value])
    selectedIds.value = Array.from(merged)
  }
}

async function runBatch(action: SessionBatchAction): Promise<void> {
  if (busy.value || selectedIds.value.length === 0) return
  if (action === 'DELETE') {
    const confirmed = window.confirm(
      `确认删除选中的 ${selectedIds.value.length} 个会话？删除仅清理对话上下文，不影响审计日志与结果快照。`,
    )
    if (!confirmed) return
  }
  busy.value = true
  try {
    const result = await api.batchManageSessions({
      session_ids: [...selectedIds.value],
      action,
    })
    showToast(result.message || `已处理 ${result.updated_count} 个会话`)
    selectedIds.value = []
    emit('changed')
    await loadList()
  } catch (error) {
    showToast(
      `批量操作失败：${error instanceof Error ? error.message : String(error)}`,
      'error',
    )
  } finally {
    busy.value = false
  }
}

function closeModal(): void {
  if (busy.value) return
  emit('close')
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      selectedIds.value = []
      void loadList()
    }
  },
)

watch(activeStatus, () => {
  selectedIds.value = []
  void loadList()
})

watch(keyword, () => {
  if (props.open) scheduleSearch()
})

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/30 p-4 backdrop-blur-sm"
      @click.self="closeModal"
    >
      <div
        class="flex max-h-[82vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl"
      >
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div>
            <h3 class="text-base font-semibold text-slate-800">会话管理</h3>
            <p class="mt-1 text-xs leading-relaxed text-slate-400">
              归档会话将从侧边栏隐藏，可随时恢复；删除仅清理对话上下文，不影响审计与快照
            </p>
          </div>
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 transition hover:border-slate-300 hover:text-slate-700 disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="busy"
            aria-label="关闭会话管理"
            @click="closeModal"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="space-y-3 border-b border-slate-100 bg-slate-50/50 px-5 py-3">
          <div class="flex flex-wrap items-center gap-2">
            <div class="inline-flex rounded-lg bg-slate-100 p-1">
              <button
                v-for="tab in statusTabs"
                :key="tab.key"
                type="button"
                class="rounded-md px-3 py-1 text-xs font-medium transition"
                :class="
                  activeStatus === tab.key
                    ? 'bg-white text-blue-700 shadow-sm'
                    : 'text-slate-500 hover:text-slate-800'
                "
                @click="activeStatus = tab.key"
              >
                {{ tab.label }}
              </button>
            </div>
            <div class="relative min-w-[200px] flex-1">
              <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <input
                v-model="keyword"
                type="text"
                placeholder="搜索会话标题或首轮问题"
                class="w-full rounded-lg border border-slate-200 bg-white py-1.5 pl-8 pr-3 text-xs text-slate-700 placeholder:text-slate-400 focus:border-blue-400 focus:outline-none focus:ring-2 focus:ring-blue-500/15"
              />
            </div>
            <button
              type="button"
              class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
              :disabled="busy || currentIds.length === 0"
              @click="toggleSelectAll"
            >
              {{ allSelected ? '取消全选' : '全选当前列表' }}
            </button>
          </div>
        </div>

        <div class="custom-scrollbar min-h-0 flex-1 overflow-y-auto px-5 py-3">
          <div v-if="loading" class="py-10 text-center text-xs text-slate-400">
            正在加载会话…
          </div>
          <div
            v-else-if="sessions.length === 0"
            class="rounded-xl border border-dashed border-slate-200 bg-slate-50/50 px-4 py-10 text-center text-xs text-slate-400"
          >
            {{ keyword.trim() ? '未找到匹配的会话' : '当前筛选条件下暂无会话' }}
          </div>
          <div v-else class="space-y-1.5">
            <label
              v-for="item in sessions"
              :key="item.session_id"
              class="flex cursor-pointer items-start gap-2.5 rounded-xl border px-3 py-2.5 transition"
              :class="
                selectedSet.has(item.session_id)
                  ? 'border-blue-200 bg-blue-50/50'
                  : 'border-slate-100 bg-white hover:border-slate-200 hover:bg-slate-50/70'
              "
            >
              <input
                type="checkbox"
                class="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600 accent-blue-600"
                :checked="selectedSet.has(item.session_id)"
                :disabled="busy"
                @change="toggleOne(item.session_id)"
              />
              <div class="min-w-0 flex-1">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="truncate text-xs font-semibold text-slate-800">
                    {{ item.title || '新对话' }}
                  </span>
                  <span
                    v-if="item.is_pinned"
                    class="inline-flex items-center gap-0.5 rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700"
                  >
                    <Pin class="h-2.5 w-2.5" /> 置顶
                  </span>
                  <span
                    v-if="item.is_archived"
                    class="inline-flex items-center gap-0.5 rounded-full border border-slate-200 bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600"
                  >
                    <Archive class="h-2.5 w-2.5" /> 已归档
                  </span>
                </div>
                <div
                  v-if="item.first_question && item.first_question !== item.title"
                  class="mt-1 truncate text-[11px] text-slate-500"
                >
                  首问：{{ item.first_question }}
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-2 text-[10px] text-slate-400">
                  <span>{{ item.turn_count ?? item.turns?.length ?? 0 }} 轮对话</span>
                  <span>更新于 {{ formatTime(item.updated_at) }}</span>
                  <span v-if="item.archived_at">归档于 {{ formatTime(item.archived_at) }}</span>
                </div>
              </div>
            </label>
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-3">
          <div class="text-xs text-slate-500">
            已选择 <span class="font-semibold text-blue-700">{{ selectedIds.length }}</span> 个会话
            <span v-if="partiallySelected" class="ml-1 text-[11px] text-slate-400">（可全选当前列表）</span>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-slate-300 hover:text-slate-800 disabled:cursor-not-allowed disabled:opacity-40"
              :disabled="busy || selectedIds.length === 0"
              @click="runBatch('ARCHIVE')"
            >
              <Archive class="h-3.5 w-3.5" />
              批量归档
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-xs font-medium text-emerald-700 transition hover:bg-emerald-100 disabled:cursor-not-allowed disabled:opacity-40"
              :disabled="busy || selectedIds.length === 0"
              @click="runBatch('UNARCHIVE')"
            >
              <RotateCcw class="h-3.5 w-3.5" />
              批量恢复
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-xs font-medium text-rose-700 transition hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-40"
              :disabled="busy || selectedIds.length === 0"
              @click="runBatch('DELETE')"
            >
              <Trash2 class="h-3.5 w-3.5" />
              批量删除
            </button>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>
