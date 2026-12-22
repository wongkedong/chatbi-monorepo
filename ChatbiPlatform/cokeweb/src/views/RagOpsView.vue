<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import PageHeader from '@/components/PageHeader.vue'
import RecallDebugSandbox from '@/components/RecallDebugSandbox.vue'
import { api } from '@/api/client'
import type {
  RagEvalItemOut,
  RagEvalRunDetailOut,
  RagEvalRunOut,
  RagVersionBuildRequest,
  RagVersionOut,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(defineProps<{ active?: boolean }>(), { active: false })

type RagOpsTab = 'versions' | 'eval' | 'sandbox'

const subTab = ref<RagOpsTab>('versions')
const tabOptions: Array<{ key: RagOpsTab; label: string; desc: string }> = [
  {
    key: 'versions',
    label: '索引版本与留优切换',
    desc: 'ES 8.x 多版本向量索引构建、离线评测触发、历史最佳留存与线上 Alias 原子切换',
  },
  {
    key: 'eval',
    label: '离线评测对比',
    desc: 'Recall@5 / Recall@10 / MRR / NDCG@10 双版本 ECharts 并排对比与未命中题目明细',
  },
  {
    key: 'sandbox',
    label: '在线召回调试沙盒',
    desc: '三路混合召回分路得分、RRF + Rerank 最终 Top K 与关系网图拓扑补全可视化',
  },
]

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', { hour12: false })
}

function formatMetric(value?: number | null): string {
  if (value === undefined || value === null) return '-'
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed.toFixed(3) : '-'
}

function metricOf(version: RagVersionOut, key: string): number | null {
  const metrics = (version.metrics_json || {}) as Record<string, unknown>
  const value = Number(metrics[key])
  return Number.isFinite(value) ? value : null
}

function statusBadgeClass(status?: string | null): string {
  const value = String(status || '').toUpperCase()
  if (value === 'READY') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  if (value === 'FAILED') return 'border-rose-200 bg-rose-50 text-rose-700'
  if (value === 'BUILDING') return 'border-amber-200 bg-amber-50 text-amber-700'
  return 'border-slate-200 bg-slate-50 text-slate-600'
}

function weightsSummary(version: RagVersionOut): string {
  return `BM25 ${Number(version.bm25_weight || 0).toFixed(2)} / 向量 ${Number(
    version.vector_weight || 0,
  ).toFixed(2)} / RRF k ${version.rrf_k || 60}`
}

/* ----------------------------- Tab 1：索引版本 ----------------------------- */

const versions = ref<RagVersionOut[]>([])
const versionsLoading = ref(false)
const runningEvalId = ref('')
const markingBestId = ref('')
const activatingId = ref('')
const deletingId = ref('')

async function loadVersions(): Promise<void> {
  versionsLoading.value = true
  try {
    versions.value = await api.listRagVersions()
  } catch (error) {
    showToast(`加载 RAG 索引版本失败：${errorMessage(error)}`, 'error')
  } finally {
    versionsLoading.value = false
  }
}

const buildOpen = ref(false)
const building = ref(false)
const buildForm = reactive({
  version_id: '',
  embedding_model: 'BAAI/bge-small-zh-v1.5',
  embedding_dim: 512,
  bm25_weight: 0.4,
  vector_weight: 0.6,
  rrf_k: 60,
  notes: '',
})

function openBuildModal(): void {
  buildForm.version_id = ''
  buildForm.embedding_model = 'BAAI/bge-small-zh-v1.5'
  buildForm.embedding_dim = 512
  buildForm.bm25_weight = 0.4
  buildForm.vector_weight = 0.6
  buildForm.rrf_k = 60
  buildForm.notes = ''
  buildOpen.value = true
}

async function submitBuild(): Promise<void> {
  if (building.value) return
  const model = buildForm.embedding_model.trim()
  if (!model) {
    showToast('请填写 Embedding 模型名或本地微调权重路径', 'error')
    return
  }
  const bm25 = Number(buildForm.bm25_weight)
  const vector = Number(buildForm.vector_weight)
  if (!Number.isFinite(bm25) || bm25 < 0 || !Number.isFinite(vector) || vector < 0) {
    showToast('BM25 权重与向量权重必须为非负数值', 'error')
    return
  }
  building.value = true
  try {
    const payload: RagVersionBuildRequest = {
      version_id: buildForm.version_id.trim() || null,
      embedding_model: model,
      embedding_dim: Number(buildForm.embedding_dim) > 0 ? Math.round(Number(buildForm.embedding_dim)) : null,
      bm25_weight: bm25,
      vector_weight: vector,
      rrf_k: Math.max(1, Math.round(Number(buildForm.rrf_k) || 60)),
      notes: buildForm.notes.trim(),
    }
    const created = await api.buildRagVersion(payload)
    showToast(`新索引版本 ${created.version_id} 构建完成（${created.doc_count} 条语义字段卡片）`)
    buildOpen.value = false
    await loadVersions()
  } catch (error) {
    showToast(`构建新索引版本失败：${errorMessage(error)}`, 'error')
  } finally {
    building.value = false
  }
}

const exportOpen = ref(false)
const exporting = ref(false)
const exportForm = reactive({
  version_id: '',
  dataset_tag: 'ALL',
  max_cases: 5000,
})

function openExportModal(): void {
  const active = versions.value.find((item) => item.is_active)
  const best = versions.value.find((item) => item.is_best)
  exportForm.version_id = active?.version_id || best?.version_id || versions.value[0]?.version_id || ''
  exportForm.dataset_tag = 'ALL'
  exportForm.max_cases = 5000
  exportOpen.value = true
}

async function submitExport(): Promise<void> {
  if (exporting.value) return
  exporting.value = true
  try {
    const { blob, filename } = await api.exportRagTriplets({
      version_id: exportForm.version_id || undefined,
      dataset_tag: exportForm.dataset_tag.trim() || 'ALL',
      max_cases: Math.max(1, Math.round(Number(exportForm.max_cases) || 500)),
    })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
    showToast(`已导出脱敏微调三元组 JSONL：${filename}`)
    exportOpen.value = false
  } catch (error) {
    showToast(`导出三元组 JSONL 失败：${errorMessage(error)}`, 'error')
  } finally {
    exporting.value = false
  }
}

async function runEvaluation(version: RagVersionOut): Promise<void> {
  if (runningEvalId.value) return
  runningEvalId.value = version.version_id
  try {
    const result = await api.runRagEvaluation({
      version_id: version.version_id,
      dataset_tag: 'ALL',
      auto_mark_best: false,
    })
    showToast(
      `评测完成：Recall@5 ${formatMetric(result.recall_at_5)} · Recall@10 ${formatMetric(
        result.recall_at_10,
      )} · MRR ${formatMetric(result.mrr)} · NDCG@10 ${formatMetric(result.ndcg_at_10)}`,
    )
    evalDetails.value = { ...evalDetails.value, [result.eval_id]: result }
    await loadVersions()
    if (subTab.value === 'eval') await loadEvalRuns()
  } catch (error) {
    showToast(`离线评测失败：${errorMessage(error)}`, 'error')
  } finally {
    runningEvalId.value = ''
  }
}

async function markBest(version: RagVersionOut): Promise<void> {
  if (markingBestId.value) return
  markingBestId.value = version.version_id
  try {
    await api.markBestRagVersion(version.version_id)
    showToast(`版本 ${version.version_id} 已设为历史最佳留存版本`)
    await loadVersions()
  } catch (error) {
    showToast(`标记最佳版本失败：${errorMessage(error)}`, 'error')
  } finally {
    markingBestId.value = ''
  }
}

async function activateVersion(version: RagVersionOut): Promise<void> {
  if (activatingId.value) return
  const confirmed = window.confirm(
    `确认将线上 Alias「coke_semantic_active」原子切换至版本 ${version.version_id}？\n切换零中断，旧版本仍可随时一键回切。`,
  )
  if (!confirmed) return
  activatingId.value = version.version_id
  try {
    await api.activateRagVersion(version.version_id)
    showToast(`线上 Alias 已切换至版本 ${version.version_id}`)
    await loadVersions()
  } catch (error) {
    showToast(`切换线上版本失败：${errorMessage(error)}`, 'error')
  } finally {
    activatingId.value = ''
  }
}

async function deleteVersion(version: RagVersionOut): Promise<void> {
  if (version.is_active || deletingId.value) return
  const confirmed = window.confirm(`确认删除历史索引版本 ${version.version_id}？对应 ES 物理索引将同步清理。`)
  if (!confirmed) return
  deletingId.value = version.version_id
  try {
    await api.deleteRagVersion(version.version_id)
    showToast(`索引版本 ${version.version_id} 已删除`)
    await loadVersions()
  } catch (error) {
    showToast(`删除索引版本失败：${errorMessage(error)}`, 'error')
  } finally {
    deletingId.value = ''
  }
}

/* ----------------------------- Tab 2：离线评测对比 ----------------------------- */

const evalRuns = ref<RagEvalRunOut[]>([])
const evalRunsLoading = ref(false)
const selectedEvalIds = ref<string[]>([])
const expandedEvalId = ref('')
const evalDetails = ref<Record<string, RagEvalRunDetailOut>>({})
const loadingDetailId = ref('')

async function loadEvalRuns(): Promise<void> {
  evalRunsLoading.value = true
  try {
    const data = await api.listRagEvalRuns({ page: 1, page_size: 100 })
    evalRuns.value = data.items || []
    selectedEvalIds.value = selectedEvalIds.value.filter((id) =>
      evalRuns.value.some((run) => run.eval_id === id),
    )
    await renderCompareChart()
  } catch (error) {
    showToast(`加载召回评测批次失败：${errorMessage(error)}`, 'error')
  } finally {
    evalRunsLoading.value = false
  }
}

function onCompareChange(evalId: string, event: Event): void {
  const checked = Boolean((event.target as HTMLInputElement).checked)
  if (checked) {
    if (selectedEvalIds.value.includes(evalId)) return
    if (selectedEvalIds.value.length >= 2) {
      ;(event.target as HTMLInputElement).checked = false
      showToast('最多勾选两个评测批次进行并排对比', 'error')
      return
    }
    selectedEvalIds.value = [...selectedEvalIds.value, evalId]
  } else {
    selectedEvalIds.value = selectedEvalIds.value.filter((id) => id !== evalId)
  }
  void renderCompareChart()
}

const compareRuns = computed<RagEvalRunOut[]>(() =>
  selectedEvalIds.value
    .map((id) => evalRuns.value.find((run) => run.eval_id === id))
    .filter((run): run is RagEvalRunOut => Boolean(run)),
)

async function toggleEvalDetail(run: RagEvalRunOut): Promise<void> {
  if (expandedEvalId.value === run.eval_id) {
    expandedEvalId.value = ''
    return
  }
  expandedEvalId.value = run.eval_id
  if (evalDetails.value[run.eval_id]) return
  loadingDetailId.value = run.eval_id
  try {
    const detail = await api.getRagEvalRun(run.eval_id)
    evalDetails.value = { ...evalDetails.value, [detail.eval_id]: detail }
  } catch (error) {
    showToast(`加载召回逐题明细失败：${errorMessage(error)}`, 'error')
  } finally {
    loadingDetailId.value = ''
  }
}

function allItemsOf(evalId: string): RagEvalItemOut[] {
  return evalDetails.value[evalId]?.items || []
}

function missedItemsOf(evalId: string): RagEvalItemOut[] {
  return allItemsOf(evalId).filter((item) => !(item.hit_at_5 && item.hit_at_10))
}

function bitemBadgeClass(ok: boolean): string {
  return ok
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
    : 'border-rose-200 bg-rose-50 text-rose-700'
}

/* ----------------------------- ECharts 图表 ----------------------------- */

const compareChartRef = ref<HTMLDivElement | null>(null)
let compareChart: ECharts | null = null

async function renderCompareChart(): Promise<void> {
  await nextTick()
  if (subTab.value !== 'eval') return
  const container = compareChartRef.value
  if (!container) return
  if (compareRuns.value.length < 2) {
    if (compareChart) {
      compareChart.dispose()
      compareChart = null
    }
    container.innerHTML = ''
    return
  }
  if (!compareChart) compareChart = echarts.init(container)
  const runs = compareRuns.value.slice(0, 2)
  const labels = ['Recall@5', 'Recall@10', 'MRR', 'NDCG@10']
  const colors = ['#2563eb', '#10b981']
  const option: EChartsOption = {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0, textStyle: { color: '#475569', fontSize: 11 } },
    grid: { left: 52, right: 24, top: 42, bottom: 30 },
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: '#475569', fontSize: 11 },
    },
    yAxis: {
      type: 'value',
      name: '得分',
      min: 0,
      max: 1,
      axisLabel: { color: '#64748b', fontSize: 10 },
      splitLine: { lineStyle: { color: '#e2e8f0' } },
    },
    series: runs.map((run, index) => ({
      name: `${run.version_id || '未知版本'} · ${run.dataset_tag || 'ALL'}`,
      type: 'bar',
      barMaxWidth: 28,
      itemStyle: { color: colors[index % colors.length] },
      data: [
        Number(run.recall_at_5 || 0),
        Number(run.recall_at_10 || 0),
        Number(run.mrr || 0),
        Number(run.ndcg_at_10 || 0),
      ],
    })),
  }
  compareChart.setOption(option, true)
  compareChart.resize()
}

function handleResize(): void {
  if (compareChart) compareChart.resize()
}

async function selectSubTab(tab: RagOpsTab): Promise<void> {
  if (subTab.value === tab) return
  subTab.value = tab
  if (tab === 'versions') {
    await loadVersions()
  } else if (tab === 'eval') {
    await loadEvalRuns()
    await renderCompareChart()
  } else if (tab === 'sandbox') {
    if (!versions.value.length) await loadVersions()
  }
}

async function refreshAll(): Promise<void> {
  await loadVersions()
  if (subTab.value === 'eval') {
    await loadEvalRuns()
    await renderCompareChart()
  }
}

watch(
  () => props.active,
  (active) => {
    if (active) void refreshAll()
  },
)

onMounted(() => {
  window.addEventListener('resize', handleResize)
  if (props.active) void refreshAll()
})

onUnmounted(() => {
  window.removeEventListener('resize', handleResize)
  if (compareChart) {
    compareChart.dispose()
    compareChart = null
  }
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="RAG 索引与召回评测中心"
      description="管理 ES 8.x 多版本向量索引与别名留优切换、三路混合召回离线评测及三元组导出并提供在线召回调试沙盒，为 RAG 召回质量优化提供版本底座。"
    >
      <div class="flex flex-wrap items-center gap-1 rounded-xl bg-slate-100 p-1">
        <button
          v-for="tab in tabOptions"
          :key="tab.key"
          type="button"
          class="whitespace-nowrap rounded-lg px-3 py-2 text-xs font-medium transition"
          :class="subTab === tab.key ? 'bg-white text-blue-700 shadow-sm' : 'text-slate-600 hover:text-slate-900'"
          :title="tab.desc"
          @click="selectSubTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>
    </PageHeader>

    <div class="rounded-2xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
      <PageHeader
        compact
        :title="tabOptions.find((item) => item.key === subTab)?.label || ''"
        :description="tabOptions.find((item) => item.key === subTab)?.desc || ''"
      />
    </div>

    <!-- Tab 1：索引版本与留优切换 -->
    <div v-if="subTab === 'versions'" class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div class="text-xs leading-relaxed text-slate-500">
          当前线上读取 ES Alias <span class="font-mono text-slate-700">coke_semantic_active</span>，每次切换均为单次原子操作，历史 READY 版本可秒级回切。
        </div>
        <div class="flex flex-wrap gap-2">
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 transition hover:text-slate-900"
            :disabled="versionsLoading"
            @click="loadVersions"
          >
            {{ versionsLoading ? '刷新中…' : '刷新版本列表' }}
          </button>
          <button
            type="button"
            class="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-700 transition hover:bg-emerald-100"
            @click="openExportModal"
          >
            导出微调三元组 JSONL
          </button>
          <button
            type="button"
            class="rounded-lg bg-blue-600 px-3 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
            @click="openBuildModal"
          >
            + 构建新索引版本
          </button>
        </div>
      </div>

      <div
        v-if="versionsLoading && !versions.length"
        class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400"
      >
        加载 RAG 索引版本中…
      </div>
      <div
        v-else-if="!versions.length"
        class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-sm text-slate-400"
      >
        暂无向量索引版本，请点击“+ 构建新索引版本”创建首个版本。
      </div>
      <div v-else class="space-y-3">
        <article
          v-for="version in versions"
          :key="version.version_id"
          class="rounded-2xl border bg-white p-4 shadow-sm transition"
          :class="version.is_active ? 'border-blue-300 ring-1 ring-blue-100' : 'border-slate-200'"
        >
          <div class="flex flex-col justify-between gap-3 xl:flex-row xl:items-start">
            <div class="min-w-0 flex-1 space-y-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-mono text-sm font-semibold text-slate-900">{{ version.version_id }}</span>
                <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="statusBadgeClass(version.status)">
                  {{ version.status }}
                </span>
                <span
                  v-if="version.is_active"
                  class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700"
                >
                  当前线上
                </span>
                <span
                  v-if="version.is_best"
                  class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700"
                >
                  历史最佳
                </span>
                <span class="text-[11px] text-slate-400">{{ formatTime(version.created_at) }}</span>
              </div>
              <div class="grid grid-cols-1 gap-x-6 gap-y-1 text-[11px] text-slate-600 sm:grid-cols-2 xl:grid-cols-3">
                <div class="truncate">
                  物理索引：<span class="font-mono text-slate-700">{{ version.es_index_name }}</span>
                </div>
                <div class="truncate">
                  Embedding 模型：<span class="font-mono text-slate-700">{{ version.embedding_model }}</span>
                </div>
                <div>维度：<strong class="text-slate-800">{{ version.embedding_dim }}</strong> 维</div>
                <div>权重：<span class="font-mono">{{ weightsSummary(version) }}</span></div>
                <div>文档数：<strong class="text-slate-800">{{ version.doc_count }}</strong></div>
                <div v-if="version.notes" class="truncate">备注：{{ version.notes }}</div>
              </div>
              <div class="flex flex-wrap gap-x-4 gap-y-1 rounded-xl border border-slate-100 bg-slate-50/70 px-3 py-2 text-[11px] text-slate-600">
                <span>Recall@5 <strong class="text-blue-700">{{ formatMetric(metricOf(version, 'recall_at_5')) }}</strong></span>
                <span>Recall@10 <strong class="text-blue-700">{{ formatMetric(metricOf(version, 'recall_at_10')) }}</strong></span>
                <span>MRR <strong class="text-emerald-700">{{ formatMetric(metricOf(version, 'mrr')) }}</strong></span>
                <span>NDCG@10 <strong class="text-emerald-700">{{ formatMetric(metricOf(version, 'ndcg_at_10')) }}</strong></span>
              </div>
            </div>

            <div class="flex shrink-0 flex-wrap items-center gap-2 xl:justify-end">
              <button
                type="button"
                class="rounded-lg border border-blue-200 bg-blue-50/60 px-3 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100 disabled:opacity-50"
                :disabled="version.status !== 'READY' || runningEvalId === version.version_id"
                @click="runEvaluation(version)"
              >
                {{ runningEvalId === version.version_id ? '评测中…' : '离线评测' }}
              </button>
              <button
                type="button"
                class="rounded-lg border border-amber-200 bg-amber-50/60 px-3 py-1.5 text-xs font-medium text-amber-700 transition hover:bg-amber-100 disabled:opacity-50"
                :disabled="version.status !== 'READY' || version.is_best || markingBestId === version.version_id"
                @click="markBest(version)"
              >
                {{ markingBestId === version.version_id ? '标记中…' : '设为最佳' }}
              </button>
              <button
                type="button"
                class="rounded-lg border border-emerald-200 bg-emerald-50/60 px-3 py-1.5 text-xs font-medium text-emerald-700 transition hover:bg-emerald-100 disabled:opacity-50"
                :disabled="version.status !== 'READY' || version.is_active || activatingId === version.version_id"
                @click="activateVersion(version)"
              >
                {{ activatingId === version.version_id ? '切换中…' : '切换线上' }}
              </button>
              <button
                type="button"
                class="rounded-lg border border-rose-200 bg-rose-50/60 px-3 py-1.5 text-xs font-medium text-rose-700 transition hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-40"
                :disabled="version.is_active || deletingId === version.version_id"
                :title="version.is_active ? '当前 is_active 线上版本禁止删除' : '删除历史废弃版本并清理 ES 物理索引'"
                @click="deleteVersion(version)"
              >
                {{ deletingId === version.version_id ? '删除中…' : '删除' }}
              </button>
            </div>
          </div>
        </article>
      </div>
    </div>

    <!-- Tab 2：离线评测对比 -->
    <div v-if="subTab === 'eval'" class="space-y-4">
      <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div>
            <span class="text-sm font-semibold text-slate-800">双版本评测并排对比</span>
            <span class="ml-2 text-xs text-slate-400">在下方列表勾选两个评测批次查看 Recall@5 / Recall@10 / MRR / NDCG@10 柱状图</span>
          </div>
          <div class="flex items-center gap-2">
            <span class="text-[11px] text-slate-500">已选 {{ selectedEvalIds.length }}/2</span>
            <button
              type="button"
              class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:text-slate-900"
              :disabled="evalRunsLoading"
              @click="loadEvalRuns"
            >
              {{ evalRunsLoading ? '刷新中…' : '刷新' }}
            </button>
          </div>
        </div>
        <div v-show="compareRuns.length >= 2" ref="compareChartRef" class="h-72 w-full" />
        <div
          v-if="compareRuns.length < 2"
          class="rounded-xl border border-dashed border-slate-300 p-8 text-center text-xs text-slate-400"
        >
          请从评测批次列表中勾选两个批次进行对比
        </div>
      </div>

      <div
        v-if="evalRunsLoading && !evalRuns.length"
        class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400"
      >
        加载召回评测批次中…
      </div>
      <div
        v-else-if="!evalRuns.length"
        class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-sm text-slate-400"
      >
        暂无召回评测批次，请先在版本列表对任一索引版本执行“离线评测”。
      </div>
      <div v-else class="space-y-3">
        <article
          v-for="run in evalRuns"
          :key="run.eval_id"
          class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"
        >
          <div class="flex flex-col justify-between gap-3 p-4 lg:flex-row lg:items-center">
            <label class="inline-flex items-start gap-2 text-xs">
              <input
                type="checkbox"
                class="mt-1 h-4 w-4 rounded border-slate-300 text-blue-600"
                :checked="selectedEvalIds.includes(run.eval_id)"
                @change="onCompareChange(run.eval_id, $event)"
              />
              <span>
                <span class="flex flex-wrap items-center gap-2">
                  <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700">
                    {{ run.version_id || '未知版本' }}
                  </span>
                  <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-600">
                    tag: {{ run.dataset_tag || 'ALL' }}
                  </span>
                  <span class="text-[11px] text-slate-400">{{ formatTime(run.created_at) }}</span>
                </span>
                <span class="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-600">
                  <span>题目 <strong>{{ run.total_queries }}</strong></span>
                  <span>Recall@5 <strong class="text-blue-700">{{ formatMetric(run.recall_at_5) }}</strong></span>
                  <span>Recall@10 <strong class="text-blue-700">{{ formatMetric(run.recall_at_10) }}</strong></span>
                  <span>MRR <strong class="text-emerald-700">{{ formatMetric(run.mrr) }}</strong></span>
                  <span>NDCG@10 <strong class="text-emerald-700">{{ formatMetric(run.ndcg_at_10) }}</strong></span>
                  <span>平均延迟 <strong>{{ Number(run.avg_latency_ms || 0).toFixed(1) }} ms</strong></span>
                </span>
              </span>
            </label>
            <button
              type="button"
              class="inline-flex shrink-0 items-center gap-1 rounded-lg border border-blue-200 bg-blue-50/60 px-3 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
              @click="toggleEvalDetail(run)"
            >
              {{ expandedEvalId === run.eval_id ? '收起未命中明细' : '展开未命中明细' }}
            </button>
          </div>
          <div v-if="expandedEvalId === run.eval_id" class="border-t border-slate-100 bg-slate-50/70 p-4">
            <div v-if="loadingDetailId === run.eval_id" class="text-center text-xs text-slate-400">
              加载逐题召回明细中…
            </div>
            <div v-else-if="!allItemsOf(run.eval_id).length" class="text-center text-xs text-slate-400">
              暂无逐题明细
            </div>
            <template v-else>
              <div class="mb-2 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
                <span>未完全命中题目 {{ missedItemsOf(run.eval_id).length }} / {{ allItemsOf(run.eval_id).length }}</span>
                <span class="text-slate-400">仅展示 hit@5 或 hit@10 未命中的题目</span>
              </div>
              <div
                v-if="!missedItemsOf(run.eval_id).length"
                class="rounded-xl border border-emerald-200 bg-emerald-50/60 p-4 text-center text-xs text-emerald-700"
              >
                本次评测全部题目均命中 Top 5 与 Top 10
              </div>
              <div v-else class="custom-scrollbar overflow-x-auto">
                <table class="min-w-full text-left text-xs">
                  <thead class="text-[11px] uppercase tracking-wider text-slate-500">
                    <tr>
                      <th class="px-2 py-1.5">问句</th>
                      <th class="px-2 py-1.5">标准答案语义字段</th>
                      <th class="px-2 py-1.5">召回语义字段</th>
                      <th class="px-2 py-1.5">Hit@5</th>
                      <th class="px-2 py-1.5">Hit@10</th>
                      <th class="px-2 py-1.5">RR</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="item in missedItemsOf(run.eval_id)"
                      :key="item.item_id"
                      class="border-t border-slate-200/70 align-top"
                    >
                      <td class="max-w-xs px-2 py-2 text-slate-700">{{ item.question }}</td>
                      <td class="max-w-xs px-2 py-2">
                        <div class="flex flex-wrap gap-1">
                          <span
                            v-for="poolId in item.expected_pool_ids || []"
                            :key="poolId"
                            class="rounded border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] text-indigo-700"
                          >
                            {{ poolId }}
                          </span>
                        </div>
                      </td>
                      <td class="max-w-sm px-2 py-2">
                        <div v-if="(item.recalled_pool_ids || []).length" class="flex flex-wrap gap-1">
                          <span
                            v-for="poolId in (item.recalled_pool_ids || []).slice(0, 10)"
                            :key="poolId"
                            class="rounded border border-slate-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-slate-600"
                          >
                            {{ poolId }}
                          </span>
                        </div>
                        <span v-else class="text-[11px] text-slate-400">无召回结果</span>
                      </td>
                      <td class="px-2 py-2">
                        <span
                          class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                          :class="bitemBadgeClass(item.hit_at_5)"
                        >
                          {{ item.hit_at_5 ? 'TRUE' : 'FALSE' }}
                        </span>
                      </td>
                      <td class="px-2 py-2">
                        <span
                          class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                          :class="bitemBadgeClass(item.hit_at_10)"
                        >
                          {{ item.hit_at_10 ? 'TRUE' : 'FALSE' }}
                        </span>
                      </td>
                      <td class="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-slate-500">
                        {{ Number(item.reciprocal_rank || 0).toFixed(3) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
          </div>
        </article>
      </div>
    </div>

    <!-- Tab 3：在线召回调试沙盒 -->
    <div v-if="subTab === 'sandbox'" class="space-y-4">
      <RecallDebugSandbox :versions="versions" />
    </div>

    <!-- 构建新索引版本弹窗 -->
    <div
      v-if="buildOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      @click.self="buildOpen = false"
    >
      <div class="w-full max-w-2xl rounded-2xl bg-white p-5 shadow-2xl">
        <h3 class="text-sm font-semibold text-slate-900">构建新向量索引版本</h3>
        <p class="mt-1 text-[11px] leading-relaxed text-slate-500">
          将基于全部活跃且未熔断语义字段生成富语义卡片，调用 cokeai 编码并写入独立物理索引 coke_semantic_{version_id}；新版本不会自动切换线上 Alias。
        </p>
        <div class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">版本号（可选，留空自动生成）</span>
            <input
              v-model="buildForm.version_id"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs"
              placeholder="如 v3_bge_finance"
            />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">Embedding 模型 / 微调权重路径</span>
            <input
              v-model="buildForm.embedding_model"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs"
              placeholder="BAAI/bge-small-zh-v1.5 或 /models/bge-small-finance-v2"
            />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">向量维度</span>
            <input
              v-model.number="buildForm.embedding_dim"
              type="number"
              min="1"
              max="4096"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs"
            />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">RRF 平滑常数 k</span>
            <input
              v-model.number="buildForm.rrf_k"
              type="number"
              min="1"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs"
            />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 flex items-center justify-between font-medium">
              <span>BM25 词法权重</span>
              <span class="font-mono text-blue-700">{{ Number(buildForm.bm25_weight).toFixed(2) }}</span>
            </span>
            <input
              v-model.number="buildForm.bm25_weight"
              type="range"
              min="0"
              max="1"
              step="0.05"
              class="w-full accent-blue-600"
            />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 flex items-center justify-between font-medium">
              <span>向量稠密权重</span>
              <span class="font-mono text-emerald-700">{{ Number(buildForm.vector_weight).toFixed(2) }}</span>
            </span>
            <input
              v-model.number="buildForm.vector_weight"
              type="range"
              min="0"
              max="1"
              step="0.05"
              class="w-full accent-emerald-600"
            />
          </label>
          <label class="text-xs text-slate-600 sm:col-span-2">
            <span class="mb-1 block font-medium">备注</span>
            <input
              v-model="buildForm.notes"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs"
              placeholder="如 bge-small-finance-v2 微调版 / 纯词法基线"
            />
          </label>
        </div>
        <div class="mt-5 flex justify-end gap-2">
          <button
            type="button"
            class="rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-600"
            @click="buildOpen = false"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-60"
            :disabled="building"
            @click="submitBuild"
          >
            {{ building ? '构建中…' : '开始构建' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 导出三元组弹窗 -->
    <div
      v-if="exportOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4"
      @click.self="exportOpen = false"
    >
      <div class="w-full max-w-md rounded-2xl bg-white p-5 shadow-2xl">
        <h3 class="text-sm font-semibold text-slate-900">导出脱敏微调三元组 JSONL</h3>
        <p class="mt-1 text-[11px] leading-relaxed text-slate-500">
          遍历 VERIFIED 黄金集与已校正审计日志，导出前自动清洗手机号 / 身份证号 / 邮箱等 PII 信息，输出可用于 train_bge_small.py 的对比学习三元组。
        </p>
        <div class="mt-4 space-y-3">
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">基准索引版本（可选）</span>
            <select v-model="exportForm.version_id" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="">当前线上 / 历史最佳 / 最近 READY 版本</option>
              <option v-for="version in versions" :key="version.version_id" :value="version.version_id">
                {{ version.version_id }} · {{ version.es_index_name }}
              </option>
            </select>
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">黄金集标签（ALL 表示全部）</span>
            <input v-model="exportForm.dataset_tag" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" placeholder="ALL / phase4_110k" />
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">最大导出行数</span>
            <input
              v-model.number="exportForm.max_cases"
              type="number"
              min="1"
              max="10000"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs"
            />
          </label>
        </div>
        <div class="mt-5 flex justify-end gap-2">
          <button
            type="button"
            class="rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-600"
            @click="exportOpen = false"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-emerald-700 disabled:opacity-60"
            :disabled="exporting"
            @click="submitExport"
          >
            {{ exporting ? '导出中…' : '下载 .jsonl' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
