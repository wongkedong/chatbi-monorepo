<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { AuditLogItem } from '@/api/types'
import DslCorrectionDrawer from '@/components/DslCorrectionDrawer.vue'
import PageHeader from '@/components/PageHeader.vue'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

type FilterMode = 'ALL' | 'DOWN' | 'ABNORMAL' | 'UNREVIEWED'

const logs = ref<AuditLogItem[]>([])
const loading = ref(false)
const expanded = ref<Record<number, boolean>>({})
const filterMode = ref<FilterMode>('ALL')
const drawerOpen = ref(false)
const selectedLog = ref<AuditLogItem | null>(null)

const filterOptions: Array<{ key: FilterMode; label: string }> = [
  { key: 'ALL', label: '全部' },
  { key: 'DOWN', label: '仅看点踩' },
  { key: 'ABNORMAL', label: '异常' },
  { key: 'UNREVIEWED', label: '未审核' },
]

function isUnreviewed(log: AuditLogItem): boolean {
  const status = String(log.annotation_status || 'UNREVIEWED').toUpperCase()
  return status === 'UNREVIEWED'
}

function isAbnormal(log: AuditLogItem): boolean {
  return log.status !== 'SUCCESS'
}

const filteredLogs = computed(() => {
  if (filterMode.value === 'ALL') return logs.value
  if (filterMode.value === 'DOWN') return logs.value.filter((log) => log.user_feedback === 'DOWN')
  if (filterMode.value === 'ABNORMAL') return logs.value.filter(isAbnormal)
  return logs.value.filter(isUnreviewed)
})

function filterCount(mode: FilterMode): number {
  if (mode === 'ALL') return logs.value.length
  if (mode === 'DOWN') return logs.value.filter((log) => log.user_feedback === 'DOWN').length
  if (mode === 'ABNORMAL') return logs.value.filter(isAbnormal).length
  return logs.value.filter(isUnreviewed).length
}

async function loadLogs(): Promise<void> {
  loading.value = true
  try {
    logs.value = await api.listAuditLogs(50)
    if (selectedLog.value) {
      const latest = logs.value.find((log) => log.log_id === selectedLog.value?.log_id)
      if (latest) selectedLog.value = latest
    }
  } catch (error) {
    showToast(`加载审计日志失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function openCorrection(log: AuditLogItem): void {
  selectedLog.value = log
  drawerOpen.value = true
}

function handleAnnotated(): void {
  void loadLogs()
}

function annotationLabel(status?: string | null): string {
  const value = String(status || 'UNREVIEWED').toUpperCase()
  if (value === 'APPROVED') return '已确认'
  if (value === 'CORRECTED') return '已校正'
  if (value === 'IGNORED') return '已忽略'
  return '未审核'
}

function annotationBadgeClass(status?: string | null): string {
  const value = String(status || 'UNREVIEWED').toUpperCase()
  if (value === 'APPROVED') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (value === 'CORRECTED') return 'border-blue-200 bg-blue-50 text-blue-700'
  if (value === 'IGNORED') return 'border-slate-200 bg-slate-100 text-slate-500'
  return 'border-amber-200 bg-amber-50 text-amber-700'
}

onMounted(() => {
  if (props.active) void loadLogs()
})

watch(
  () => props.active,
  (active) => {
    if (active) void loadLogs()
  },
)

function toggleAudit(logId: number): void {
  expanded.value = { ...expanded.value, [logId]: !expanded.value[logId] }
}

function statusLabel(status: string): string {
  if (status === 'SUCCESS') return '执行成功'
  if (status === 'NEED_CLARIFICATION') return '需要澄清'
  if (status === 'OUT_OF_SCOPE') return '超出范围'
  if (status === 'ERROR') return '执行异常'
  return status
}

function statusBadgeClass(status: string): string {
  if (status === 'SUCCESS') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (status === 'NEED_CLARIFICATION') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (status === 'OUT_OF_SCOPE') return 'border-slate-200 bg-slate-100 text-slate-600'
  if (status === 'ERROR') return 'border-rose-200 bg-rose-50 text-rose-700'
  return 'border-slate-200 bg-slate-100 text-slate-600'
}

function auditUserLabel(userId: string): string {
  if (userId === 'admin') return '管理员(全量)'
  if (userId === 'mgr_a') return '基金经理A'
  if (userId === 'mgr_b') return '基金经理B'
  return userId
}

function formatDateTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

function formatJson(value: unknown): string {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="审计日志"
      description="展示最近 50 条问数链路记录（用户、问句、耗时、状态、反馈、模型版本与标注状态），支持筛选与在线校正沉淀。"
    >
      <button
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm hover:text-blue-700"
        @click="loadLogs"
      >
        <svg
          class="h-3.5 w-3.5"
          :class="loading ? 'spin' : ''"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
        >
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            d="M4 4v5h5M20 20v-5h-5M5.6 9A7 7 0 0119 8M18.4 15A7 7 0 015 16"
          />
        </svg>
        刷新日志
      </button>
    </PageHeader>

    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <button
          v-for="option in filterOptions"
          :key="option.key"
          class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium transition"
          :class="
            filterMode === option.key
              ? 'border-blue-300 bg-blue-50 text-blue-700'
              : 'border-slate-200 bg-white text-slate-600 hover:text-slate-900'
          "
          @click="filterMode = option.key"
        >
          {{ option.label }}
          <span class="rounded-full bg-white/70 px-1.5 font-mono text-[10px]">{{ filterCount(option.key) }}</span>
        </button>
      </div>
      <p class="text-xs text-slate-500">按反馈与异常状态筛选审计记录，点击卡片可展开查看 SQL、口径胶囊与在线校正。</p>
    </div>

    <div
      v-if="loading"
      class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400"
    >
      加载中…
    </div>
    <div
      v-else-if="filteredLogs.length === 0"
      class="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-400"
    >
      {{ logs.length ? '当前筛选条件下暂无审计日志。' : '暂无审计日志，先去智能问数页发起一次查询吧。' }}
    </div>
    <div v-else class="space-y-3">
      <div
        v-for="log in filteredLogs"
        :key="log.log_id"
        class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"
      >
        <div class="flex flex-col justify-between gap-3 p-4 lg:flex-row lg:items-center">
          <div class="min-w-0 flex-1">
            <div class="mb-1.5 flex flex-wrap items-center gap-2">
              <span
                class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                :class="statusBadgeClass(log.status)"
              >
                {{ statusLabel(log.status) }}
              </span>
              <span
                class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                :class="annotationBadgeClass(log.annotation_status)"
              >
                {{ annotationLabel(log.annotation_status) }}
              </span>
              <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700">
                {{ log.model_version || 'base-27b' }}
              </span>
              <span
                v-if="log.prompt_mode"
                class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                :class="
                  log.prompt_mode === 'COMPACT_LORA'
                    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                    : 'border-slate-200 bg-slate-50 text-slate-600'
                "
              >
                {{ log.prompt_mode }}
              </span>
              <span class="text-[11px] text-slate-500">{{ formatDateTime(log.created_at) }}</span>
              <span class="text-[11px] text-slate-500">
                用户：<span class="font-medium text-slate-700">{{ auditUserLabel(log.user_id) }}</span>
              </span>
              <span class="font-mono text-[11px] text-slate-400">{{ log.trace_id.slice(0, 8) }}</span>
              <span v-if="log.prompt_tokens !== null && log.prompt_tokens !== undefined" class="font-mono text-[10px] text-slate-400">
                prompt {{ log.prompt_tokens }} tok
              </span>
            </div>
            <div class="break-words text-sm font-medium text-slate-800">{{ log.question }}</div>
            <div v-if="log.answer_summary" class="mt-1 line-clamp-2 text-xs text-slate-500">
              {{ log.answer_summary }}
            </div>
          </div>
          <div class="flex flex-wrap shrink-0 items-center gap-3">
            <div class="text-right">
              <div class="text-xs font-medium text-slate-700">
                {{ log.duration_ms === null || log.duration_ms === undefined ? '-' : `${log.duration_ms} ms` }}
              </div>
              <div class="text-[11px] text-slate-400">
                行数 {{ log.row_count === null || log.row_count === undefined ? 0 : log.row_count }}
              </div>
            </div>
            <div class="text-xs">
              <span
                v-if="log.user_feedback === 'UP'"
                class="inline-flex rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 font-medium text-emerald-700"
              >
                点赞 UP
              </span>
              <span
                v-else-if="log.user_feedback === 'DOWN'"
                class="inline-flex rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 font-medium text-rose-700"
              >
                点踩 DOWN
              </span>
              <span v-else class="text-slate-400">未反馈</span>
            </div>
            <button
              class="inline-flex items-center gap-1 rounded-lg border border-indigo-200 bg-indigo-50/60 px-2.5 py-1.5 text-xs font-medium text-indigo-700 transition hover:text-indigo-900"
              @click="openCorrection(log)"
            >
              在线校正
            </button>
            <button
              class="inline-flex items-center gap-1 rounded-lg border border-blue-200 bg-blue-50/50 px-2.5 py-1.5 text-xs font-medium text-blue-600 transition hover:text-blue-800"
              @click="toggleAudit(log.log_id)"
            >
              {{ expanded[log.log_id] ? '收起详情' : '查看 DSL 与 SQL' }}
              <svg
                class="h-3.5 w-3.5 transition-transform"
                :class="expanded[log.log_id] ? 'rotate-180' : ''"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="2"
              >
                <path stroke-linecap="round" stroke-linejoin="round" d="M6 9l6 6 6-6" />
              </svg>
            </button>
          </div>
        </div>
        <div
          v-if="expanded[log.log_id]"
          class="space-y-3 border-t border-slate-100 bg-slate-50/70 p-4"
        >
          <div v-if="log.answer_summary" class="whitespace-pre-wrap text-xs leading-relaxed text-slate-600">
            <span class="font-semibold text-slate-700">摘要：</span>{{ log.answer_summary }}
          </div>
          <div v-if="log.error_message" class="text-xs text-rose-600">
            错误：{{ log.error_message }}
          </div>
          <div class="grid grid-cols-1 gap-3 xl:grid-cols-2">
            <div>
              <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                JSON DSL
              </div>
              <pre
                class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-emerald-200"
              >{{ formatJson(log.dsl) || '（未生成 DSL）' }}</pre>
            </div>
            <div>
              <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                Compiled SQL
              </div>
              <pre
                class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100"
              >{{ log.compiled_sql || '（未执行 SQL）' }}</pre>
            </div>
          </div>
          <div v-if="log.corrected_dsl_json" class="space-y-1">
            <div class="text-[11px] font-semibold uppercase tracking-wider text-blue-600">
              已校正 DSL
              <span class="ml-2 font-normal normal-case text-slate-400">
                {{ log.annotated_by || '-' }} · {{ formatDateTime(log.annotated_at) }}
              </span>
            </div>
            <pre class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-sky-200">{{ formatJson(log.corrected_dsl_json) }}</pre>
          </div>
        </div>
      </div>
    </div>

    <DslCorrectionDrawer
      v-model:open="drawerOpen"
      :log="selectedLog"
      @saved="handleAnnotated"
    />
  </section>
</template>
