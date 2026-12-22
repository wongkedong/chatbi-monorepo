<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { SnapshotRecord } from '@/api/types'
import CaliberCapsule from '@/components/CaliberCapsule.vue'
import ChartRenderer from '@/components/ChartRenderer.vue'
import DataSummaryCard from '@/components/DataSummaryCard.vue'
import DataTable from '@/components/DataTable.vue'
import SandboxCodeDrawer from '@/components/SandboxCodeDrawer.vue'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ snapshotId: string }>()

const emit = defineEmits<{
  (event: 'back'): void
  (
    event: 'continue',
    payload: { question: string; dsl: Record<string, unknown> | null },
  ): void
}>()

const snapshot = ref<SnapshotRecord | null>(null)
const loading = ref(false)
const error = ref('')
const viewMode = ref<'chart' | 'table' | 'both'>('both')

const hasChart = computed(
  () =>
    Boolean(snapshot.value?.chart_spec) &&
    snapshot.value?.chart_spec?.chart_type !== 'table_only' &&
    (snapshot.value?.rows?.length || 0) > 0,
)

const persistedSummaryText = computed(() =>
  String(snapshot.value?.summary_text || snapshot.value?.summary || '').trim(),
)
const persistedSummaryMode = computed(() =>
  String(snapshot.value?.summary_mode || '').trim().toUpperCase(),
)
const persistedRlsText = computed(() => String(snapshot.value?.rls_scope_text || '').trim())
const persistedScope = computed(() => String(snapshot.value?.aggregation_scope || '').trim())
const persistedTotalRows = computed<number | null>(() =>
  persistedScope.value === 'FULL_MEMORY' ? snapshot.value?.rows?.length ?? null : null,
)
const showPersistedSummary = computed(
  () =>
    Boolean(persistedSummaryText.value) ||
    Boolean(persistedSummaryMode.value) ||
    Boolean(persistedRlsText.value),
)

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

async function loadSnapshot(): Promise<void> {
  if (!props.snapshotId) return
  loading.value = true
  error.value = ''
  try {
    snapshot.value = await api.getSnapshot(props.snapshotId)
    viewMode.value =
      snapshot.value.chart_spec && snapshot.value.chart_spec.chart_type !== 'table_only'
        ? 'both'
        : 'table'
  } catch (err) {
    snapshot.value = null
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    loading.value = false
  }
}

function continueWithCaliber(): void {
  if (!snapshot.value) return
  emit('continue', {
    question: snapshot.value.question,
    dsl: snapshot.value.dsl_json,
  })
}

function copySnapshotId(): void {
  if (!snapshot.value) return
  const text = snapshot.value.snapshot_id
  navigator.clipboard?.writeText(text).then(
    () => showToast('快照 ID 已复制'),
    () => showToast('复制失败，请手动复制', 'error'),
  )
}

watch(() => props.snapshotId, () => void loadSnapshot(), { immediate: true })
</script>

<template>
  <section class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
      <div class="min-w-0">
        <div class="flex flex-wrap items-center gap-2">
          <span class="rounded-full border border-blue-200 bg-blue-50 px-2.5 py-0.5 text-[11px] font-semibold text-blue-700">
            结果快照
          </span>
          <span
            v-if="snapshot"
            class="rounded-full border px-2.5 py-0.5 text-[11px] font-semibold"
            :class="
              snapshot.analysis_mode === 'PYTHON_SANDBOX'
                ? 'border-violet-300 bg-violet-50 text-violet-700'
                : 'border-slate-200 bg-slate-50 text-slate-600'
            "
          >
            {{ snapshot.analysis_mode }}
          </span>
        </div>
        <h2 class="mt-2 text-lg font-semibold text-slate-900">
          {{ snapshot?.question || '正在加载快照…' }}
        </h2>
        <div v-if="snapshot" class="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-slate-400">
          <button class="font-mono text-slate-500 hover:text-blue-600" @click="copySnapshotId">
            snapshot_id: {{ snapshot.snapshot_id }}
          </button>
          <span>创建于 {{ formatTime(snapshot.created_at) }}</span>
          <span>有效期至 {{ formatTime(snapshot.expires_at) }}</span>
          <span>归属：{{ snapshot.owner_user_id }}</span>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <button
          class="rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
          @click="emit('back')"
        >
          返回智能问数
        </button>
        <button
          v-if="snapshot"
          class="rounded-xl bg-blue-600 px-3 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="continueWithCaliber"
        >
          加载此口径继续追问
        </button>
      </div>
    </div>

    <div v-if="loading" class="flex items-center justify-center gap-2 rounded-2xl border border-slate-200 bg-white p-12 text-sm text-slate-500">
      <svg class="spin h-5 w-5 text-blue-600" viewBox="0 0 24 24" fill="none">
        <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
        <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
      </svg>
      正在读取冻结快照…
    </div>

    <div v-else-if="error" class="rounded-2xl border border-rose-200 bg-rose-50 p-6 text-sm text-rose-700">
      <div class="font-semibold">无法读取该快照</div>
      <div class="mt-1 break-all">{{ error }}</div>
    </div>

    <template v-else-if="snapshot">
      <CaliberCapsule :card="snapshot.caliber_card" :trace-id="snapshot.snapshot_id" />

      <SandboxCodeDrawer
        :code="snapshot.sandbox_code"
        :analysis-mode="snapshot.analysis_mode"
      />

      <DataSummaryCard
        v-if="showPersistedSummary"
        :summary-text="persistedSummaryText"
        :rls-scope-text="persistedRlsText"
        :aggregation-scope="persistedScope"
        :summary-mode="persistedSummaryMode"
        :total-rows="persistedTotalRows"
        :displayed-rows="snapshot.rows.length"
        :is-truncated="Boolean(snapshot.is_truncated)"
        :verified="
          persistedSummaryMode === 'LLM_VERIFIED' ||
          persistedSummaryMode === 'TEMPLATE_FALLBACK'
        "
      />

      <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-2.5">
          <span class="text-xs text-slate-500">
            共 <span class="font-semibold text-slate-700">{{ snapshot.rows.length }}</span> 行冻结结果
          </span>
          <div class="inline-flex rounded-lg bg-slate-100 p-1">
            <button
              v-for="mode in ([
                { key: 'chart', label: '图表' },
                { key: 'table', label: '表格' },
                { key: 'both', label: '图表+表格' },
              ] as const)"
              :key="mode.key"
              class="rounded-md px-2.5 py-1 text-[11px] font-medium transition disabled:cursor-not-allowed disabled:opacity-40"
              :class="
                viewMode === mode.key
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-800'
              "
              :disabled="mode.key !== 'table' && !hasChart"
              @click="viewMode = mode.key"
            >
              {{ mode.label }}
            </button>
          </div>
        </div>

        <ChartRenderer
          v-if="(viewMode === 'chart' || viewMode === 'both') && hasChart"
          :spec="snapshot.chart_spec"
          :columns="snapshot.columns"
          :rows="snapshot.rows"
        />

        <DataTable
          v-if="viewMode === 'table' || viewMode === 'both' || !hasChart"
          :columns="snapshot.columns"
          :rows="snapshot.rows"
          :trace-id="snapshot.snapshot_id"
        />
      </div>
    </template>
  </section>
</template>
