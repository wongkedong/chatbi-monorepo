<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { BookOpen, Inbox, Plus, RefreshCw } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import CodeEditor from '@/components/CodeEditor.vue'
import { api } from '@/api/client'
import type { DomainOut, FewShotCreate, FewShotOut, FewShotUpdate, MemoryCandidate } from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

type MemoryTab = 'few_shots' | 'memories'

const activeTab = ref<MemoryTab>('few_shots')
const domains = ref<DomainOut[]>([])
const fewShots = ref<FewShotOut[]>([])
const domainFilter = ref('')
const loading = ref(false)
const syncingIndex = ref(false)

const memories = ref<MemoryCandidate[]>([])
const memoriesLoading = ref(false)
const memoryStatus = ref<'PENDING' | 'APPROVED' | 'REJECTED' | ''>('PENDING')
const memoryReviewingId = ref('')

const filteredFewShots = computed(() =>
  domainFilter.value
    ? fewShots.value.filter((shot) => shot.domain_id === domainFilter.value)
    : fewShots.value,
)

const pendingMemoryCount = computed(
  () => memories.value.filter((item) => item.status === 'PENDING').length,
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

async function loadDomainsAndShots(): Promise<void> {
  loading.value = true
  try {
    const [domainData, shotData] = await Promise.all([api.listDomains(), api.listFewShots()])
    domains.value = domainData
    fewShots.value = shotData
  } catch (error) {
    showToast(`加载问答样例失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

async function loadMemories(): Promise<void> {
  memoriesLoading.value = true
  try {
    memories.value = await api.listMemories({
      status: memoryStatus.value || undefined,
      limit: 100,
    })
  } catch (error) {
    showToast(`加载待审记忆失败：${errorMessage(error)}`, 'error')
  } finally {
    memoriesLoading.value = false
  }
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadDomainsAndShots(), loadMemories()])
}

async function syncIndex(): Promise<void> {
  if (syncingIndex.value) return
  syncingIndex.value = true
  try {
    const result = await api.syncAiIndex()
    if (result.success) {
      showToast(result.message || 'AI 召回索引已热刷新')
    } else {
      showToast(result.message || 'AI 索引同步失败，请检查 cokeai 服务状态', 'error')
    }
  } catch (error) {
    showToast(`同步 AI 索引失败：${errorMessage(error)}`, 'error')
  } finally {
    syncingIndex.value = false
  }
}

/* ----------------------------- 精选 Few-Shot 样例 ----------------------------- */

const fewShotModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    shot_id: '',
    domain_id: 'dom_product',
    question: '',
    dsl_json_text: '',
    note: '',
    status: 'ACTIVE',
  },
})

function openFewShotModal(shot?: FewShotOut): void {
  fewShotModal.error = ''
  if (shot) {
    fewShotModal.mode = 'edit'
    fewShotModal.form.shot_id = shot.shot_id
    fewShotModal.form.domain_id = shot.domain_id
    fewShotModal.form.question = shot.question
    fewShotModal.form.dsl_json_text = JSON.stringify(shot.dsl_json || {}, null, 2)
    fewShotModal.form.note = shot.note || ''
    fewShotModal.form.status = shot.status || 'ACTIVE'
  } else {
    fewShotModal.mode = 'create'
    fewShotModal.form.shot_id = ''
    fewShotModal.form.domain_id =
      domainFilter.value || domains.value[0]?.domain_id || 'dom_product'
    fewShotModal.form.question = ''
    fewShotModal.form.dsl_json_text = '{\n  "status": "READY",\n  "select": []\n}'
    fewShotModal.form.note = ''
    fewShotModal.form.status = 'ACTIVE'
  }
  fewShotModal.open = true
}

function parseDslJson(text: string): Record<string, unknown> {
  const trimmed = text.trim()
  if (!trimmed) throw new Error('DSL JSON 不能为空')
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('DSL JSON 不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('DSL JSON 必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

async function saveFewShot(): Promise<void> {
  if (fewShotModal.saving) return
  fewShotModal.error = ''
  fewShotModal.saving = true
  try {
    const question = fewShotModal.form.question.trim()
    if (!question) throw new Error('样例问题不能为空')
    if (!fewShotModal.form.domain_id) throw new Error('请选择所属业务域')
    const dslJson = parseDslJson(fewShotModal.form.dsl_json_text)
    if (fewShotModal.mode === 'create') {
      const payload: FewShotCreate = {
        shot_id: fewShotModal.form.shot_id.trim() || null,
        domain_id: fewShotModal.form.domain_id,
        question,
        dsl_json: dslJson,
        note: fewShotModal.form.note.trim(),
        status: fewShotModal.form.status,
      }
      await api.createFewShot(payload)
      showToast('Few-Shot 样例已创建，并已触发召回索引热刷新')
    } else {
      const payload: FewShotUpdate = {
        domain_id: fewShotModal.form.domain_id,
        question,
        dsl_json: dslJson,
        note: fewShotModal.form.note.trim(),
        status: fewShotModal.form.status,
      }
      await api.updateFewShot(fewShotModal.form.shot_id, payload)
      showToast('Few-Shot 样例已更新')
    }
    fewShotModal.open = false
    await loadDomainsAndShots()
  } catch (error) {
    fewShotModal.error = errorMessage(error)
  } finally {
    fewShotModal.saving = false
  }
}

async function deleteFewShot(shot: FewShotOut): Promise<void> {
  if (!window.confirm(`确认删除 Few-Shot 样例「${shot.shot_id}」？`)) return
  try {
    await api.deleteFewShot(shot.shot_id)
    showToast('Few-Shot 样例已删除')
    await loadDomainsAndShots()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 待审记忆审核 ----------------------------- */

async function approveMemoryItem(item: MemoryCandidate): Promise<void> {
  if (memoryReviewingId.value) return
  memoryReviewingId.value = item.memory_id
  try {
    const result = await api.approveMemory(item.memory_id)
    showToast(
      `候选记忆已转正为 Few-Shot${result.shot_id ? `（${result.shot_id}）` : ''}，检索索引已热刷新`,
    )
    await Promise.all([loadMemories(), loadDomainsAndShots()])
  } catch (error) {
    showToast(`转正候选记忆失败：${errorMessage(error)}`, 'error')
  } finally {
    memoryReviewingId.value = ''
  }
}

async function rejectMemoryItem(item: MemoryCandidate): Promise<void> {
  if (memoryReviewingId.value) return
  memoryReviewingId.value = item.memory_id
  try {
    await api.rejectMemory(item.memory_id)
    showToast('已忽略该候选记忆')
    await loadMemories()
  } catch (error) {
    showToast(`忽略候选记忆失败：${errorMessage(error)}`, 'error')
  } finally {
    memoryReviewingId.value = ''
  }
}

function switchTab(tab: MemoryTab): void {
  activeTab.value = tab
  if (tab === 'memories') void loadMemories()
}

watch(
  () => props.active,
  (active) => {
    if (active) void refreshAll()
  },
)

onMounted(() => {
  if (props.active) void refreshAll()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="问答样例与记忆库"
      description="集中维护精选 Few-Shot 问答样例与自动回流的待审候选记忆，支持一键审核转正并热刷新检索索引，为语义解析与口径对齐提供高质量提示词上下文。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        Few-Shot <span class="font-semibold text-slate-900">{{ fewShots.length }}</span>
      </span>
      <span class="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs text-amber-700">
        PENDING <span class="font-semibold">{{ pendingMemoryCount }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700 disabled:opacity-50"
        :disabled="loading || memoriesLoading"
        @click="refreshAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading || memoriesLoading ? 'spin' : ''" />
        刷新
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs font-medium text-indigo-700 shadow-sm transition hover:bg-indigo-100 disabled:opacity-50"
        :disabled="syncingIndex"
        @click="syncIndex"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="syncingIndex ? 'spin' : ''" />
        {{ syncingIndex ? '同步中…' : '热刷新检索索引' }}
      </button>
    </PageHeader>

    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="inline-flex max-w-full gap-1 overflow-x-auto rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
          :class="activeTab === 'few_shots' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
          @click="switchTab('few_shots')"
        >
          <BookOpen class="h-4 w-4" />
          精选 Few-Shot 样例
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
          :class="activeTab === 'memories' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
          @click="switchTab('memories')"
        >
          <Inbox class="h-4 w-4" />
          自动回流待审记忆
        </button>
      </div>

      <div v-if="activeTab === 'few_shots'" class="flex flex-wrap items-center gap-2">
        <label class="text-xs font-medium text-slate-500">业务域筛选</label>
        <select
          v-model="domainFilter"
          class="h-9 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-700 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
        >
          <option value="">全部业务域</option>
          <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
            {{ domain.domain_name }}（{{ domain.domain_id }}）
          </option>
        </select>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openFewShotModal()"
        >
          <Plus class="h-3.5 w-3.5" />
          新增 Few-Shot 样例
        </button>
      </div>
    </div>

    <!-- Tab 1：精选 Few-Shot 样例 -->
    <div v-if="activeTab === 'few_shots'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            Few-Shot 样例列表
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ filteredFewShots.length }} 条</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">
            按业务域维护高质量问句与标准 DSL 示例，召回后动态注入提示词以提升解析准确率；变更后自动热同步 cokeai。
          </p>
        </div>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">样例</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">业务域</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">标准 DSL</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">备注</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="shot in filteredFewShots" :key="shot.shot_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[240px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ shot.question }}</div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ shot.shot_id }}</div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-medium text-violet-700">
                  {{ shot.domain_id }}
                </span>
              </td>
              <td class="min-w-[260px] px-4 py-3">
                <pre class="custom-scrollbar max-h-36 overflow-auto rounded-xl bg-slate-900 p-2.5 text-[11px] leading-relaxed text-emerald-200">{{ JSON.stringify(shot.dsl_json || {}, null, 2) }}</pre>
              </td>
              <td class="min-w-[180px] px-4 py-3 text-xs text-slate-500">{{ shot.note || '-' }}</td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="shot.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                >
                  {{ shot.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openFewShotModal(shot)">编辑</button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteFewShot(shot)">删除</button>
              </td>
            </tr>
            <tr v-if="filteredFewShots.length === 0">
              <td colspan="6" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无 Few-Shot 样例' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Tab 2：自动回流待审记忆 -->
    <div v-else class="space-y-4">
      <div class="flex flex-wrap items-end justify-between gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div>
          <div class="text-sm font-semibold text-slate-800">自动记忆审核箱（PENDING）</div>
          <div class="mt-1 text-[11px] text-slate-400">
            线上成功问答经 PII 脱敏后自动沉淀为 PENDING 候选记忆；审核通过后一键转正写入 Few-Shot 并热刷新 cokeai 召回索引。
          </div>
        </div>
        <div class="flex flex-wrap items-end gap-2">
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">状态筛选</span>
            <select v-model="memoryStatus" class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs" @change="loadMemories">
              <option value="PENDING">PENDING</option>
              <option value="APPROVED">APPROVED</option>
              <option value="REJECTED">REJECTED</option>
              <option value="">全部</option>
            </select>
          </label>
          <button
            type="button"
            class="rounded-lg bg-slate-800 px-3 py-2 text-xs font-medium text-white hover:bg-slate-900 disabled:opacity-60"
            :disabled="memoriesLoading"
            @click="loadMemories"
          >
            {{ memoriesLoading ? '加载中…' : '刷新收件箱' }}
          </button>
        </div>
      </div>

      <div v-if="memoriesLoading" class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400">
        加载候选记忆收件箱中…
      </div>
      <div v-else-if="!memories.length" class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-sm text-slate-400">
        当前筛选条件下暂无候选记忆，线上成功问答将自动脱敏沉淀至此。
      </div>
      <div v-else class="space-y-3">
        <article
          v-for="item in memories"
          :key="item.memory_id"
          class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm"
        >
          <div class="flex flex-col justify-between gap-3 lg:flex-row lg:items-start">
            <div class="min-w-0 flex-1 space-y-2">
              <div class="flex flex-wrap items-center gap-1.5">
                <span
                  class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                  :class="
                    item.status === 'PENDING'
                      ? 'border-amber-200 bg-amber-50 text-amber-700'
                      : item.status === 'APPROVED'
                        ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                        : 'border-slate-200 bg-slate-50 text-slate-500'
                  "
                >
                  {{ item.status }}
                </span>
                <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-medium text-violet-700">
                  {{ item.engine_mode || 'DSL' }}
                </span>
                <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-600">
                  {{ item.domain_id || 'dom_product' }}
                </span>
                <span class="text-[11px] text-slate-400">{{ formatTime(item.created_at) }}</span>
                <span class="font-mono text-[10px] text-slate-400">{{ String(item.memory_id).slice(0, 8) }}</span>
              </div>
              <div class="text-sm font-medium text-slate-800">{{ item.question }}</div>
              <div v-if="item.schema_summary" class="text-[11px] text-slate-500">
                {{ item.schema_summary }}
              </div>
              <details class="text-xs text-slate-500">
                <summary class="cursor-pointer select-none text-blue-600">查看脱敏 DSL / S2SQL</summary>
                <div class="mt-2 grid grid-cols-1 gap-2 lg:grid-cols-2">
                  <div class="min-w-0">
                    <div class="mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">DSL</div>
                    <pre class="custom-scrollbar max-h-56 overflow-auto rounded-xl bg-slate-900 p-3 text-[11px] leading-relaxed text-emerald-200">{{ item.dsl_json ? JSON.stringify(item.dsl_json, null, 2) : '暂无 DSL' }}</pre>
                  </div>
                  <div class="min-w-0">
                    <div class="mb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-400">S2SQL</div>
                    <pre class="custom-scrollbar max-h-56 overflow-auto rounded-xl bg-slate-900 p-3 text-[11px] leading-relaxed text-sky-100">{{ item.s2sql || '暂无 S2SQL（DSL 模式）' }}</pre>
                  </div>
                </div>
              </details>
            </div>
            <div class="flex shrink-0 flex-wrap items-center gap-2">
              <button
                v-if="item.status === 'PENDING'"
                class="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
                :disabled="memoryReviewingId === item.memory_id"
                @click="approveMemoryItem(item)"
              >
                {{ memoryReviewingId === item.memory_id ? '处理中…' : '转正为 Few-Shot' }}
              </button>
              <button
                v-if="item.status === 'PENDING'"
                class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-60"
                :disabled="memoryReviewingId === item.memory_id"
                @click="rejectMemoryItem(item)"
              >
                忽略
              </button>
              <span v-if="item.status === 'APPROVED'" class="text-[11px] font-medium text-emerald-700">
                已转正{{ item.reviewed_by ? ` · ${item.reviewed_by}` : '' }}
              </span>
              <span v-if="item.status === 'REJECTED'" class="text-[11px] font-medium text-slate-400">
                已忽略{{ item.reviewed_by ? ` · ${item.reviewed_by}` : '' }}
              </span>
            </div>
          </div>
        </article>
      </div>
    </div>

    <!-- Few-Shot 样例编辑弹窗 -->
    <div
      v-if="fewShotModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="fewShotModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ fewShotModal.mode === 'create' ? '新增动态 Few-Shot 样例' : '编辑动态 Few-Shot 样例' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="fewShotModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">样例 ID（可留空自动生成）</label>
              <input
                v-model="fewShotModal.form.shot_id"
                :disabled="fewShotModal.mode === 'edit'"
                placeholder="例如 shot_prod_latest"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域 *</label>
              <select
                v-model="fewShotModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">样例问题 *</label>
            <input
              v-model="fewShotModal.form.question"
              placeholder="输入高质量历史问题"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">标准 DSL（JSON）*</label>
            <CodeEditor
              v-model="fewShotModal.form.dsl_json_text"
              lang="json"
              min-height="180px"
              max-height="320px"
            />
          </div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">备注 / 口径说明</label>
              <input
                v-model="fewShotModal.form.note"
                placeholder="说明该样例覆盖的查询模式或口径要点"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="fewShotModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div v-if="fewShotModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ fewShotModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="fewShotModal.open = false">取消</button>
          <button :disabled="fewShotModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveFewShot">
            {{ fewShotModal.saving ? '保存中…' : '保存样例' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
