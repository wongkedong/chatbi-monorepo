<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type {
  AbMetricRow,
  AbMetricsResponse,
  DomainOut,
  EngineMode,
  EvalItemOut,
  EvalRunDetailOut,
  EvalRunOut,
  EvalRunRequest,
  GoldenCaseOut,
  GoldenSplit,
  GoldenStatus,
  MemoryCandidate,
  ModelRouteCreate,
  ModelRouteOut,
  PromptMode,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(defineProps<{ active?: boolean }>(), { active: false })

type ModelOpsTab = 'golden' | 'eval' | 'routes' | 'memories'

interface RouteDraft {
  display_name: string
  adapter_model_name: string
  prompt_mode: PromptMode
  engine_mode: EngineMode
  sc_votes: number
  traffic_weight: number
  domainText: string
  is_fallback: boolean
  is_enabled: boolean
  description: string
}

const subTab = ref<ModelOpsTab>('golden')
const tabOptions: Array<{ key: ModelOpsTab; label: string; desc: string }> = [
  { key: 'golden', label: '黄金标注集与语料导出', desc: '黄金集 CRUD、筛选与带 PII 清洗的微调 JSONL 导出' },
  { key: 'eval', label: '离线回归评测与对比', desc: '批量回归评测、按 model_version × engine_mode 双批次 ECharts 对比与逐题 Diff' },
  { key: 'routes', label: '模型路由与线上 AB 监控', desc: '多版本/LoRA 灰度路由热配置、engine_mode/sc_votes 配置与 AB 指标聚合' },
  { key: 'memories', label: '自动记忆审核箱（PENDING）', desc: '成功问答自动脱敏沉淀的 PENDING 候选记忆，支持查看 DSL/S2SQL 并一键转正为 Few-Shot' },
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

function formatPercent(value: number, digits = 1): string {
  return `${(Number(value || 0) * 100).toFixed(digits)}%`
}

function splitTags(value: string): string[] {
  const result: string[] = []
  for (const item of String(value || '').split(/[,，]/)) {
    const text = item.trim()
    if (text && !result.includes(text)) result.push(text)
  }
  return result
}

function parseJsonObject(text: string, label: string): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(text) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      showToast(`${label} 必须为 JSON 对象`, 'error')
      return null
    }
    return parsed as Record<string, unknown>
  } catch (error) {
    showToast(`${label} JSON 语法错误：${errorMessage(error)}`, 'error')
    return null
  }
}

/* ----------------------------- 业务域 ----------------------------- */

const domains = ref<DomainOut[]>([])
const domainIds = computed<string[]>(() => {
  const ids = domains.value.map((item) => item.domain_id)
  for (const fixed of ['dom_product', 'dom_limit', 'dom_credit_risk', 'dom_trade_flow']) {
    if (!ids.includes(fixed)) ids.push(fixed)
  }
  return ids
})

async function loadDomains(): Promise<void> {
  try {
    domains.value = await api.listDomains()
  } catch {
    domains.value = []
  }
}

/* ----------------------------- Tab 1：黄金标注集 ----------------------------- */

const goldenCases = ref<GoldenCaseOut[]>([])
const goldenLoading = ref(false)
const goldenFilters = reactive({ domain_id: '', split: '', status: '', tag: '' })

const goldenModalOpen = ref(false)
const editingCaseId = ref<string | null>(null)
const goldenSaving = ref(false)
const goldenForm = reactive({
  domain_id: 'dom_product',
  question: '',
  expectedDslText: '',
  previousDslText: '',
  split: 'TRAIN' as GoldenSplit,
  status: 'VERIFIED' as GoldenStatus,
  tagsText: '',
})

const exportOpen = ref(false)
const exporting = ref(false)
const exportForm = reactive({
  format: 'openai',
  prompt_mode: 'COMPACT_LORA' as PromptMode,
  split: 'TRAIN' as GoldenSplit,
  domain_id: '',
})

function sampleDslText(): string {
  return JSON.stringify(
    {
      status: 'READY',
      select: [{ pool_id: 'pool_prod_code', agg: 'NONE' }],
      time_range: { time_pool_id: 'pool_trade_date', type: 'LATEST' },
      filters: { logic: 'AND', conditions: [] },
      order_by: [],
      limit: 1000,
    },
    null,
    2,
  )
}

async function loadGoldenCases(): Promise<void> {
  goldenLoading.value = true
  try {
    goldenCases.value = await api.listGoldenCases({
      domain_id: goldenFilters.domain_id || undefined,
      split: goldenFilters.split || undefined,
      status: goldenFilters.status || undefined,
      tag: goldenFilters.tag.trim() || undefined,
    })
  } catch (error) {
    showToast(`加载黄金标注集失败：${errorMessage(error)}`, 'error')
  } finally {
    goldenLoading.value = false
  }
}

function openCreateGolden(): void {
  editingCaseId.value = null
  goldenForm.domain_id = goldenFilters.domain_id || 'dom_product'
  goldenForm.question = ''
  goldenForm.expectedDslText = sampleDslText()
  goldenForm.previousDslText = ''
  goldenForm.split = (goldenFilters.split as GoldenSplit) || 'TRAIN'
  goldenForm.status = 'VERIFIED'
  goldenForm.tagsText = ''
  goldenModalOpen.value = true
}

function openEditGolden(item: GoldenCaseOut): void {
  editingCaseId.value = item.case_id
  goldenForm.domain_id = item.domain_id || 'dom_product'
  goldenForm.question = item.question || ''
  goldenForm.expectedDslText = JSON.stringify(item.expected_dsl_json || {}, null, 2)
  goldenForm.previousDslText = item.previous_dsl_json
    ? JSON.stringify(item.previous_dsl_json, null, 2)
    : ''
  goldenForm.split = (item.split as GoldenSplit) || 'TRAIN'
  goldenForm.status = (item.status as GoldenStatus) || 'VERIFIED'
  goldenForm.tagsText = (item.tags || []).join(', ')
  goldenModalOpen.value = true
}

async function saveGolden(): Promise<void> {
  if (goldenSaving.value) return
  const question = goldenForm.question.trim()
  if (!question) {
    showToast('请填写问句', 'error')
    return
  }
  const expected = parseJsonObject(goldenForm.expectedDslText, '期望 DSL')
  if (!expected) return
  let previous: Record<string, unknown> | null = null
  if (goldenForm.previousDslText.trim()) {
    previous = parseJsonObject(goldenForm.previousDslText, '上一轮 DSL')
    if (!previous) return
  }
  goldenSaving.value = true
  try {
    const tags = splitTags(goldenForm.tagsText)
    if (editingCaseId.value) {
      await api.updateGoldenCase(editingCaseId.value, {
        domain_id: goldenForm.domain_id || 'dom_product',
        question,
        previous_dsl_json: previous,
        expected_dsl_json: expected,
        tags,
        split: goldenForm.split,
        status: goldenForm.status,
      })
      showToast('黄金用例已更新')
    } else {
      await api.createGoldenCase({
        domain_id: goldenForm.domain_id || 'dom_product',
        question,
        previous_dsl_json: previous,
        expected_dsl_json: expected,
        tags,
        split: goldenForm.split,
        status: goldenForm.status,
      })
      showToast('黄金用例已创建')
    }
    goldenModalOpen.value = false
    await loadGoldenCases()
  } catch (error) {
    showToast(`保存黄金用例失败：${errorMessage(error)}`, 'error')
  } finally {
    goldenSaving.value = false
  }
}

async function deleteGolden(item: GoldenCaseOut): Promise<void> {
  if (!window.confirm(`确认删除黄金用例「${item.question}」？`)) return
  try {
    await api.deleteGoldenCase(item.case_id)
    showToast('黄金用例已删除')
    await loadGoldenCases()
  } catch (error) {
    showToast(`删除黄金用例失败：${errorMessage(error)}`, 'error')
  }
}

function openExportModal(): void {
  exportForm.domain_id = goldenFilters.domain_id || ''
  exportForm.split = (goldenFilters.split as GoldenSplit) || 'TRAIN'
  exportOpen.value = true
}

async function submitExport(): Promise<void> {
  if (exporting.value) return
  exporting.value = true
  try {
    const { blob, filename } = await api.exportGoldenJsonl({
      domain_id: exportForm.domain_id || undefined,
      split: exportForm.split,
      fmt: exportForm.format,
      prompt_mode: exportForm.prompt_mode,
    })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
    showToast(`已导出脱敏微调 JSONL：${filename}`)
    exportOpen.value = false
  } catch (error) {
    showToast(`导出 JSONL 失败：${errorMessage(error)}`, 'error')
  } finally {
    exporting.value = false
  }
}

/* ----------------------------- Tab 2：离线回归评测 ----------------------------- */

const evalRuns = ref<EvalRunOut[]>([])
const evalRunsLoading = ref(false)
const runningEval = ref(false)
const evalForm = reactive({
  run_name: '',
  model_version: 'base-27b',
  prompt_mode: 'FULL' as PromptMode,
  engine_mode: 'DSL' as EngineMode,
  sc_votes: 1,
  domain_id: '',
  split: 'EVAL' as GoldenSplit,
})
const selectedEvalIds = ref<string[]>([])
const expandedEvalId = ref('')
const evalDetails = ref<Record<string, EvalRunDetailOut>>({})
const loadingDetailId = ref('')

watch(
  () => evalForm.model_version,
  (version) => {
    const normalized = version.trim().toLowerCase()
    if (normalized.includes('lora')) evalForm.prompt_mode = 'COMPACT_LORA'
    else if (normalized.includes('base') || normalized.includes('27b')) evalForm.prompt_mode = 'FULL'
  },
)

async function loadEvalRuns(): Promise<void> {
  evalRunsLoading.value = true
  try {
    const data = await api.listEvalRuns({ page: 1, page_size: 50 })
    evalRuns.value = data.items || []
    selectedEvalIds.value = selectedEvalIds.value.filter((id) =>
      evalRuns.value.some((run) => run.eval_id === id),
    )
    await renderCompareChart()
  } catch (error) {
    showToast(`加载评测批次失败：${errorMessage(error)}`, 'error')
  } finally {
    evalRunsLoading.value = false
  }
}

async function submitEval(): Promise<void> {
  if (runningEval.value) return
  const version = evalForm.model_version.trim() || 'base-27b'
  runningEval.value = true
  try {
    const payload: EvalRunRequest = {
      run_name: evalForm.run_name.trim(),
      model_version: version,
      prompt_mode: evalForm.prompt_mode,
      engine_mode: evalForm.engine_mode,
      sc_votes: evalForm.sc_votes,
      domain_id: evalForm.domain_id || null,
      split: evalForm.split,
    }
    const result = await api.runEvaluation(payload)
    evalDetails.value = { ...evalDetails.value, [result.eval_id]: result }
    expandedEvalId.value = result.eval_id
    showToast(
      `评测完成：语义等价率 ${formatPercent(result.dsl_equiv_rate)}，SQL 编译通过率 ${formatPercent(result.sql_compile_pass_rate)}`,
    )
    await loadEvalRuns()
  } catch (error) {
    showToast(`发起回归评测失败：${errorMessage(error)}`, 'error')
  } finally {
    runningEval.value = false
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

const compareRuns = computed<EvalRunOut[]>(() =>
  selectedEvalIds.value
    .map((id) => evalRuns.value.find((run) => run.eval_id === id))
    .filter((run): run is EvalRunOut => Boolean(run)),
)

async function toggleEvalDetail(run: EvalRunOut): Promise<void> {
  if (expandedEvalId.value === run.eval_id) {
    expandedEvalId.value = ''
    return
  }
  expandedEvalId.value = run.eval_id
  if (evalDetails.value[run.eval_id]) return
  loadingDetailId.value = run.eval_id
  try {
    const detail = await api.getEvalRun(run.eval_id)
    evalDetails.value = { ...evalDetails.value, [detail.eval_id]: detail }
  } catch (error) {
    showToast(`加载逐题评测明细失败：${errorMessage(error)}`, 'error')
  } finally {
    loadingDetailId.value = ''
  }
}

function itemBadgeClass(ok: boolean): string {
  return ok
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
    : 'border-rose-200 bg-rose-50 text-rose-700'
}

/* ----------------------------- Tab 3：模型路由与 AB 指标 ----------------------------- */

const routes = ref<ModelRouteOut[]>([])
const routeEdits = ref<Record<string, RouteDraft>>({})
const routesLoading = ref(false)
const savingRouteId = ref('')
const createRouteOpen = ref(false)
const newRoute = reactive({
  route_id: '',
  display_name: '',
  adapter_model_name: '',
  prompt_mode: 'FULL' as PromptMode,
  engine_mode: 'DSL' as EngineMode,
  sc_votes: 1,
  traffic_weight: 0,
  domainText: '',
  is_fallback: false,
  is_enabled: true,
  description: '',
})

const abMetrics = ref<AbMetricsResponse | null>(null)
const abLoading = ref(false)
const abDays = ref(7)
const abDomain = ref('')

const abRows = computed<AbMetricRow[]>(() => abMetrics.value?.rows || [])

function routeToDraft(route: ModelRouteOut): RouteDraft {
  const mode = String(route.engine_mode || 'DSL').toUpperCase()
  return {
    display_name: route.display_name || '',
    adapter_model_name: route.adapter_model_name || '',
    prompt_mode: (route.prompt_mode === 'COMPACT_LORA' ? 'COMPACT_LORA' : 'FULL') as PromptMode,
    engine_mode: (mode === 'S2SQL' || mode === 'AUTO' ? mode : 'DSL') as EngineMode,
    sc_votes: Math.max(1, Math.min(9, Number(route.sc_votes || 1))),
    traffic_weight: Number(route.traffic_weight || 0),
    domainText: (route.domain_pinning || []).join(', '),
    is_fallback: Boolean(route.is_fallback),
    is_enabled: Boolean(route.is_enabled),
    description: route.description || '',
  }
}

async function loadRoutes(): Promise<void> {
  routesLoading.value = true
  try {
    const data = await api.listModelRoutes()
    routes.value = data
    const edits: Record<string, RouteDraft> = {}
    for (const route of data) edits[route.route_id] = routeToDraft(route)
    routeEdits.value = edits
  } catch (error) {
    showToast(`加载模型路由失败：${errorMessage(error)}`, 'error')
  } finally {
    routesLoading.value = false
  }
}

async function saveRoute(route: ModelRouteOut): Promise<void> {
  if (savingRouteId.value) return
  const draft = routeEdits.value[route.route_id]
  if (!draft) return
  if (!draft.display_name.trim() || !draft.adapter_model_name.trim()) {
    showToast('展示名称与 Adapter 模型名不能为空', 'error')
    return
  }
  savingRouteId.value = route.route_id
  try {
    await api.updateModelRoute(route.route_id, {
      display_name: draft.display_name.trim(),
      adapter_model_name: draft.adapter_model_name.trim(),
      prompt_mode: draft.prompt_mode,
      engine_mode: draft.engine_mode,
      sc_votes: Math.max(1, Math.min(9, Math.round(Number(draft.sc_votes || 1)))),
      traffic_weight: Math.max(0, Math.min(100, Math.round(Number(draft.traffic_weight || 0)))),
      domain_pinning: splitTags(draft.domainText),
      is_fallback: draft.is_fallback,
      is_enabled: draft.is_enabled,
      description: draft.description.trim(),
    })
    showToast(`路由 ${route.route_id} 已保存并热同步生效`)
    await loadRoutes()
    await loadAbMetrics()
  } catch (error) {
    showToast(`保存路由失败：${errorMessage(error)}`, 'error')
  } finally {
    savingRouteId.value = ''
  }
}

async function deleteRoute(route: ModelRouteOut): Promise<void> {
  if (!window.confirm(`确认删除模型路由「${route.route_id}」？`)) return
  try {
    await api.deleteModelRoute(route.route_id)
    showToast(`路由 ${route.route_id} 已删除`)
    await loadRoutes()
    await loadAbMetrics()
  } catch (error) {
    showToast(`删除路由失败：${errorMessage(error)}`, 'error')
  }
}

function openCreateRoute(): void {
  newRoute.route_id = ''
  newRoute.display_name = ''
  newRoute.adapter_model_name = ''
  newRoute.prompt_mode = 'FULL'
  newRoute.engine_mode = 'DSL'
  newRoute.sc_votes = 1
  newRoute.traffic_weight = 0
  newRoute.domainText = ''
  newRoute.is_fallback = false
  newRoute.is_enabled = true
  newRoute.description = ''
  createRouteOpen.value = true
}

async function submitCreateRoute(): Promise<void> {
  const routeId = newRoute.route_id.trim()
  const displayName = newRoute.display_name.trim()
  const adapterName = newRoute.adapter_model_name.trim()
  if (!routeId || !displayName || !adapterName) {
    showToast('route_id、展示名称与 Adapter 模型名不能为空', 'error')
    return
  }
  try {
    const payload: ModelRouteCreate = {
      route_id: routeId,
      display_name: displayName,
      adapter_model_name: adapterName,
      prompt_mode: newRoute.prompt_mode,
      engine_mode: newRoute.engine_mode,
      sc_votes: Math.max(1, Math.min(9, Math.round(Number(newRoute.sc_votes || 1)))),
      traffic_weight: Math.max(0, Math.min(100, Math.round(Number(newRoute.traffic_weight || 0)))),
      domain_pinning: splitTags(newRoute.domainText),
      is_fallback: newRoute.is_fallback,
      is_enabled: newRoute.is_enabled,
      description: newRoute.description.trim(),
      summary_enabled: true,
      summary_model_version: null,
    }
    await api.createModelRoute(payload)
    showToast(`路由 ${routeId} 已创建并热同步生效`)
    createRouteOpen.value = false
    await loadRoutes()
    await loadAbMetrics()
  } catch (error) {
    showToast(`创建路由失败：${errorMessage(error)}`, 'error')
  }
}

async function loadAbMetrics(): Promise<void> {
  abLoading.value = true
  try {
    abMetrics.value = await api.getAbMetrics({
      days: abDays.value,
      domain_id: abDomain.value.trim() || undefined,
    })
    await renderAbCharts()
  } catch (error) {
    showToast(`加载 AB 指标失败：${errorMessage(error)}`, 'error')
  } finally {
    abLoading.value = false
  }
}

/* ----------------------------- Tab 4：自动记忆审核箱（PENDING） ----------------------------- */

const memories = ref<MemoryCandidate[]>([])
const memoriesLoading = ref(false)
const memoryStatus = ref<'PENDING' | 'APPROVED' | 'REJECTED' | ''>('PENDING')
const memoryReviewingId = ref('')

async function loadMemories(): Promise<void> {
  memoriesLoading.value = true
  try {
    memories.value = await api.listMemories({
      status: memoryStatus.value || undefined,
      limit: 100,
    })
  } catch (error) {
    showToast(`加载自动记忆审核箱失败：${errorMessage(error)}`, 'error')
  } finally {
    memoriesLoading.value = false
  }
}

async function approveMemoryItem(item: MemoryCandidate): Promise<void> {
  if (memoryReviewingId.value) return
  memoryReviewingId.value = item.memory_id
  try {
    await api.approveMemory(item.memory_id)
    showToast(`候选记忆已转正为 Few-Shot（engine_mode=${item.engine_mode}）`)
    await loadMemories()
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

/* ----------------------------- ECharts 图表 ----------------------------- */

const compareChartRef = ref<HTMLDivElement | null>(null)
const abDistChartRef = ref<HTMLDivElement | null>(null)
const abPerfChartRef = ref<HTMLDivElement | null>(null)
let compareChart: ECharts | null = null
let abDistChart: ECharts | null = null
let abPerfChart: ECharts | null = null

function disposeChart(chart: ECharts | null): null {
  if (chart) chart.dispose()
  return null
}

async function renderCompareChart(): Promise<void> {
  await nextTick()
  if (subTab.value !== 'eval') return
  const container = compareChartRef.value
  if (!container) return
  if (compareRuns.value.length < 2) {
    compareChart = disposeChart(compareChart)
    container.innerHTML = ''
    return
  }
  if (!compareChart) compareChart = echarts.init(container)
  const runs = compareRuns.value.slice(0, 2)
  const labels = runs.map((run, index) => {
    const name = run.run_name || `${run.model_version}-${index + 1}`
    return `${name}（${run.model_version} × ${run.engine_mode || 'DSL'}）`
  })
  const option: EChartsOption = {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0, textStyle: { color: '#475569', fontSize: 11 } },
    grid: { left: 52, right: 58, top: 42, bottom: 34 },
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: '#475569', fontSize: 11 },
    },
    yAxis: [
      {
        type: 'value',
        name: '比率(%)',
        min: 0,
        max: 100,
        axisLabel: { formatter: '{value}%', color: '#64748b', fontSize: 10 },
        splitLine: { lineStyle: { color: '#e2e8f0' } },
      },
      {
        type: 'value',
        name: '延迟(ms) / Token',
        axisLabel: { color: '#64748b', fontSize: 10 },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '语义等价率 / 准确率(%)',
        type: 'bar',
        yAxisIndex: 0,
        barMaxWidth: 24,
        itemStyle: { color: '#3b82f6' },
        data: runs.map((run) => Number((Number(run.dsl_equiv_rate || 0) * 100).toFixed(2))),
      },
      {
        name: 'SQL编译通过率(%)',
        type: 'bar',
        yAxisIndex: 0,
        barMaxWidth: 24,
        itemStyle: { color: '#10b981' },
        data: runs.map((run) => Number((Number(run.sql_compile_pass_rate || 0) * 100).toFixed(2))),
      },
      {
        name: '平均延迟(ms)',
        type: 'bar',
        yAxisIndex: 1,
        barMaxWidth: 24,
        itemStyle: { color: '#f59e0b' },
        data: runs.map((run) => Number(run.avg_latency_ms || 0)),
      },
      {
        name: '平均Prompt Token',
        type: 'bar',
        yAxisIndex: 1,
        barMaxWidth: 24,
        itemStyle: { color: '#8b5cf6' },
        data: runs.map((run) => Number(run.avg_prompt_tokens || 0)),
      },
    ],
  }
  compareChart.setOption(option, true)
  compareChart.resize()
}

async function renderAbCharts(): Promise<void> {
  await nextTick()
  if (subTab.value !== 'routes') return
  const rows = abRows.value
  const labels = rows.map(
    (row) =>
      `${row.model_version} × ${row.engine_mode || 'DSL'} · ${row.prompt_mode} · ${row.sc_votes || 1}x`,
  )

  const distContainer = abDistChartRef.value
  if (distContainer) {
    if (!abDistChart) abDistChart = echarts.init(distContainer)
    const distOption: EChartsOption = {
      tooltip: { trigger: 'item' },
      legend: { bottom: 0, textStyle: { color: '#475569', fontSize: 11 } },
      series: [
        {
          name: '请求量分布',
          type: 'pie',
          radius: ['40%', '68%'],
          center: ['50%', '45%'],
          label: { formatter: '{b}\n{c} 次', fontSize: 10, color: '#475569' },
          data: rows.map((row) => ({
            name: `${row.model_version} × ${row.engine_mode || 'DSL'} · ${row.prompt_mode} · ${row.sc_votes || 1}x`,
            value: Number(row.request_count || 0),
          })),
        },
      ],
    }
    abDistChart.setOption(distOption, true)
    abDistChart.resize()
  }

  const perfContainer = abPerfChartRef.value
  if (perfContainer) {
    if (!abPerfChart) abPerfChart = echarts.init(perfContainer)
    const perfOption: EChartsOption = {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, textStyle: { color: '#475569', fontSize: 11 } },
      grid: { left: 52, right: 64, top: 42, bottom: 54 },
      xAxis: {
        type: 'category',
        data: labels,
        axisLabel: { color: '#475569', fontSize: 10, interval: 0, rotate: labels.length > 2 ? 12 : 0 },
      },
      yAxis: [
        {
          type: 'value',
          name: 'P95延迟(ms)',
          axisLabel: { color: '#64748b', fontSize: 10 },
          splitLine: { lineStyle: { color: '#e2e8f0' } },
        },
        {
          type: 'value',
          name: '平均 Token',
          axisLabel: { color: '#64748b', fontSize: 10 },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: 'P95延迟(ms)',
          type: 'bar',
          yAxisIndex: 0,
          barMaxWidth: 24,
          itemStyle: { color: '#f59e0b' },
          data: rows.map((row) => Number(row.p95_latency_ms || 0)),
        },
        {
          name: '平均 Prompt Token',
          type: 'bar',
          yAxisIndex: 1,
          barMaxWidth: 24,
          itemStyle: { color: '#3b82f6' },
          data: rows.map((row) => Number(row.avg_prompt_tokens || 0)),
        },
        {
          name: '平均 Completion Token',
          type: 'bar',
          yAxisIndex: 1,
          barMaxWidth: 24,
          itemStyle: { color: '#8b5cf6' },
          data: rows.map((row) => Number(row.avg_completion_tokens || 0)),
        },
      ],
    }
    abPerfChart.setOption(perfOption, true)
    abPerfChart.resize()
  }
}

function handleResize(): void {
  compareChart?.resize()
  abDistChart?.resize()
  abPerfChart?.resize()
}

async function refreshAll(): Promise<void> {
  await loadDomains()
  await loadGoldenCases()
  await loadEvalRuns()
  await loadRoutes()
  await loadAbMetrics()
  await loadMemories()
  await nextTick()
  if (subTab.value === 'eval') await renderCompareChart()
  if (subTab.value === 'routes') await renderAbCharts()
}

function switchTab(tab: ModelOpsTab): void {
  subTab.value = tab
}

watch(subTab, async (tab) => {
  if (tab === 'eval') {
    await loadEvalRuns()
    await renderCompareChart()
  } else if (tab === 'routes') {
    await loadRoutes()
    await loadAbMetrics()
    await renderAbCharts()
  } else if (tab === 'memories') {
    await loadMemories()
  } else {
    await loadGoldenCases()
  }
})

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
  compareChart = disposeChart(compareChart)
  abDistChart = disposeChart(abDistChart)
  abPerfChart = disposeChart(abPerfChart)
})

function evalItemsOf(evalId: string): EvalItemOut[] {
  return evalDetails.value[evalId]?.items || []
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="标注与模型提效中心 · ModelOps"
      description="管理员专属：黄金标注集 CRUD 与脱敏 JSONL 导出、离线回归评测对比、多版本/LoRA 灰度路由与线上 AB 指标监控。"
    >
      <div class="flex flex-wrap items-center gap-1 rounded-xl bg-slate-100 p-1">
        <button
          v-for="tab in tabOptions"
          :key="tab.key"
          class="whitespace-nowrap rounded-lg px-3 py-2 text-xs font-medium transition"
          :class="subTab === tab.key ? 'bg-white text-blue-700 shadow-sm' : 'text-slate-600 hover:text-slate-900'"
          :title="tab.desc"
          @click="switchTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>
    </PageHeader>

    <div class="rounded-2xl border border-slate-200 bg-white px-4 py-3 shadow-card">
      <PageHeader
        compact
        :title="tabOptions.find((item) => item.key === subTab)?.label || ''"
        :description="tabOptions.find((item) => item.key === subTab)?.desc || ''"
      />
    </div>

    <!-- Tab 1：黄金标注集与语料导出 -->
    <div v-if="subTab === 'golden'" class="space-y-4">
      <div class="flex flex-wrap items-end gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <label class="text-xs text-slate-600">
          <span class="mb-1 block font-medium">业务域</span>
          <select v-model="goldenFilters.domain_id" class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
            <option value="">全部业务域</option>
            <option v-for="domainId in domainIds" :key="domainId" :value="domainId">{{ domainId }}</option>
          </select>
        </label>
        <label class="text-xs text-slate-600">
          <span class="mb-1 block font-medium">切分</span>
          <select v-model="goldenFilters.split" class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
            <option value="">全部</option>
            <option value="TRAIN">TRAIN</option>
            <option value="EVAL">EVAL</option>
          </select>
        </label>
        <label class="text-xs text-slate-600">
          <span class="mb-1 block font-medium">状态</span>
          <select v-model="goldenFilters.status" class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
            <option value="">全部</option>
            <option value="DRAFT">DRAFT</option>
            <option value="VERIFIED">VERIFIED</option>
            <option value="ARCHIVED">ARCHIVED</option>
          </select>
        </label>
        <label class="text-xs text-slate-600">
          <span class="mb-1 block font-medium">标签</span>
          <input
            v-model="goldenFilters.tag"
            class="w-32 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs"
            placeholder="如 badcase"
          />
        </label>
        <button
          class="rounded-lg bg-slate-800 px-3 py-2 text-xs font-medium text-white hover:bg-slate-900"
          @click="loadGoldenCases"
        >
          筛选
        </button>
        <button
          class="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 hover:text-slate-900"
          @click="Object.assign(goldenFilters, { domain_id: '', split: '', status: '', tag: '' }); loadGoldenCases()"
        >
          重置
        </button>
        <div class="ml-auto flex flex-wrap gap-2">
          <button
            class="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
            @click="openExportModal"
          >
            导出脱敏微调 JSONL
          </button>
          <button
            class="rounded-lg bg-blue-600 px-3 py-2 text-xs font-medium text-white hover:bg-blue-700"
            @click="openCreateGolden"
          >
            新增黄金用例
          </button>
        </div>
      </div>

      <div v-if="goldenLoading" class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400">
        加载黄金标注集中…
      </div>
      <div v-else-if="!goldenCases.length" class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-sm text-slate-400">
        暂无黄金标注用例，可点击“新增黄金用例”或在审计日志中在线校正沉淀。
      </div>
      <div v-else class="space-y-3">
        <article
          v-for="item in goldenCases"
          :key="item.case_id"
          class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm"
        >
          <div class="flex flex-col justify-between gap-3 lg:flex-row lg:items-start">
            <div class="min-w-0 flex-1 space-y-2">
              <div class="flex flex-wrap items-center gap-2">
                <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700">{{ item.domain_id }}</span>
                <span class="rounded-full border px-2 py-0.5 text-[11px] font-semibold" :class="item.split === 'EVAL' ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-sky-200 bg-sky-50 text-sky-700'">{{ item.split }}</span>
                <span class="rounded-full border px-2 py-0.5 text-[11px] font-semibold" :class="item.status === 'VERIFIED' ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-50 text-slate-600'">{{ item.status }}</span>
                <span
                  v-for="tag in item.tags || []"
                  :key="tag"
                  class="rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-600"
                >#{{ tag }}</span>
                <span class="font-mono text-[10px] text-slate-400">{{ item.case_id.slice(0, 8) }}</span>
              </div>
              <div class="text-sm font-medium text-slate-800">{{ item.question }}</div>
              <details class="text-xs text-slate-500">
                <summary class="cursor-pointer select-none text-blue-600">查看期望 DSL</summary>
                <pre class="custom-scrollbar mt-2 max-h-60 overflow-auto rounded-xl bg-slate-900 p-3 text-[11px] leading-relaxed text-emerald-200">{{ JSON.stringify(item.expected_dsl_json, null, 2) }}</pre>
              </details>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <button
                class="rounded-lg border border-blue-200 bg-blue-50/60 px-3 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100"
                @click="openEditGolden(item)"
              >
                编辑
              </button>
              <button
                class="rounded-lg border border-rose-200 bg-rose-50/60 px-3 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-100"
                @click="deleteGolden(item)"
              >
                删除
              </button>
            </div>
          </div>
        </article>
      </div>
    </div>

    <!-- Tab 2：离线回归评测与对比 -->
    <div v-if="subTab === 'eval'" class="space-y-4">
      <form class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm" @submit.prevent="submitEval">
        <div class="mb-3 text-sm font-semibold text-slate-800">发起回归评测</div>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-7">
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">批次名称</span>
            <input v-model="evalForm.run_name" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" placeholder="如 lora-eval-v1" />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">模型版本</span>
            <input
              v-model="evalForm.model_version"
              list="model-version-options"
              class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs"
              placeholder="base-27b / lora-finance-v1"
            />
            <datalist id="model-version-options">
              <option value="base-27b" />
              <option value="lora-finance-v1" />
            </datalist>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">Prompt 模式</span>
            <select v-model="evalForm.prompt_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="FULL">FULL</option>
              <option value="COMPACT_LORA">COMPACT_LORA</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">引擎策略</span>
            <select v-model="evalForm.engine_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="DSL">DSL</option>
              <option value="S2SQL">S2SQL</option>
              <option value="AUTO">AUTO</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">自洽投票</span>
            <select v-model.number="evalForm.sc_votes" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option :value="1">1x（关闭）</option>
              <option :value="3">3x（OnePassSC）</option>
              <option :value="5">5x</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">业务域（可选）</span>
            <select v-model="evalForm.domain_id" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="">全部业务域</option>
              <option v-for="domainId in domainIds" :key="domainId" :value="domainId">{{ domainId }}</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">黄金集切分</span>
            <select v-model="evalForm.split" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="EVAL">EVAL</option>
              <option value="TRAIN">TRAIN</option>
            </select>
          </label>
        </div>
        <div class="mt-3 flex items-center justify-end gap-2">
          <span class="text-[11px] text-slate-400">评测按 model_version × engine_mode × sc_votes 落库 ai_eval_run / ai_eval_item，模型版本含 lora 时自动切换 COMPACT_LORA。</span>
          <button
            type="submit"
            class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
            :disabled="runningEval"
          >
            {{ runningEval ? '评测执行中…' : '开始离线评测' }}
          </button>
        </div>
      </form>

      <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div>
            <span class="text-sm font-semibold text-slate-800">双批次并排对比（model_version × engine_mode）</span>
            <span class="ml-2 text-xs text-slate-400">在下方列表勾选两个评测批次查看准确率、SQL 编译通过率、延迟与平均 Token 的 ECharts 对比</span>
          </div>
          <span class="text-[11px] text-slate-500">已选 {{ selectedEvalIds.length }}/2</span>
        </div>
        <div v-show="compareRuns.length >= 2" ref="compareChartRef" class="h-72 w-full" />
        <div
          v-if="compareRuns.length < 2"
          class="rounded-xl border border-dashed border-slate-300 p-8 text-center text-xs text-slate-400"
        >
          请从评测批次列表中勾选两个批次进行对比
        </div>
      </div>

      <div v-if="evalRunsLoading" class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400">
        加载评测批次中…
      </div>
      <div v-else-if="!evalRuns.length" class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-sm text-slate-400">
        暂无评测批次，请先发起一次离线回归评测。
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
                  <span class="text-sm font-semibold text-slate-800">{{ run.run_name || '未命名评测批次' }}</span>
                  <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[11px] text-indigo-700">{{ run.model_version }}</span>
                  <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-600">{{ run.prompt_mode }}</span>
                  <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[10px] font-semibold text-violet-700">{{ run.engine_mode || 'DSL' }} · {{ run.sc_votes || 1 }}x</span>
                  <span class="text-[11px] text-slate-400">{{ formatTime(run.created_at) }}</span>
                </span>
                <span class="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-600">
                  <span>用例 {{ run.total_cases }}</span>
                  <span>语义等价率 <strong class="text-blue-700">{{ formatPercent(run.dsl_equiv_rate) }}</strong></span>
                  <span>SQL编译通过率 <strong class="text-emerald-700">{{ formatPercent(run.sql_compile_pass_rate) }}</strong></span>
                  <span>平均延迟 <strong>{{ Number(run.avg_latency_ms || 0).toFixed(1) }} ms</strong></span>
                  <span>平均Prompt <strong>{{ Number(run.avg_prompt_tokens || 0).toFixed(1) }} tok</strong></span>
                </span>
              </span>
            </label>
            <button
              class="inline-flex shrink-0 items-center gap-1 rounded-lg border border-blue-200 bg-blue-50/60 px-3 py-1.5 text-xs font-medium text-blue-700"
              @click="toggleEvalDetail(run)"
            >
              {{ expandedEvalId === run.eval_id ? '收起逐题 Diff' : '展开逐题 Diff' }}
            </button>
          </div>
          <div v-if="expandedEvalId === run.eval_id" class="border-t border-slate-100 bg-slate-50/70 p-4">
            <div v-if="loadingDetailId === run.eval_id" class="text-center text-xs text-slate-400">加载逐题明细中…</div>
            <div v-else-if="!evalItemsOf(run.eval_id).length" class="text-center text-xs text-slate-400">暂无逐题明细</div>
            <div v-else class="custom-scrollbar overflow-x-auto">
              <table class="min-w-full text-left text-xs">
                <thead class="text-[11px] uppercase tracking-wider text-slate-500">
                  <tr>
                    <th class="px-2 py-1.5">问句</th>
                    <th class="px-2 py-1.5">严格匹配</th>
                    <th class="px-2 py-1.5">语义等价</th>
                    <th class="px-2 py-1.5">SQL编译</th>
                    <th class="px-2 py-1.5">延迟/Prompt</th>
                    <th class="px-2 py-1.5">Diff 摘要</th>
                  </tr>
                </thead>
                <tbody>
                  <tr
                    v-for="item in evalItemsOf(run.eval_id)"
                    :key="item.item_id"
                    class="border-t border-slate-200/70 align-top"
                  >
                    <td class="max-w-xs px-2 py-2 text-slate-700">{{ item.question }}</td>
                    <td class="px-2 py-2">
                      <span class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold" :class="itemBadgeClass(item.dsl_exact_match)">{{ item.dsl_exact_match ? 'TRUE' : 'FALSE' }}</span>
                    </td>
                    <td class="px-2 py-2">
                      <span class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold" :class="itemBadgeClass(item.dsl_semantic_equiv)">{{ item.dsl_semantic_equiv ? 'TRUE' : 'FALSE' }}</span>
                    </td>
                    <td class="px-2 py-2">
                      <span class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold" :class="itemBadgeClass(item.sql_compile_ok)">{{ item.sql_compile_ok ? 'PASS' : 'FAIL' }}</span>
                    </td>
                    <td class="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-slate-500">{{ item.latency_ms }} ms / {{ item.prompt_tokens }} tok</td>
                    <td class="max-w-md px-2 py-2 text-[11px] text-rose-600">
                      <span v-if="item.diff_summary">{{ item.diff_summary }}</span>
                      <span v-else class="text-emerald-600">一致</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </article>
      </div>
    </div>

    <!-- Tab 3：模型路由与线上 AB 监控 -->
    <div v-if="subTab === 'routes'" class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="text-sm font-semibold text-slate-800">多版本 / LoRA 路由策略</div>
        <button
          class="rounded-lg bg-blue-600 px-3 py-2 text-xs font-medium text-white hover:bg-blue-700"
          @click="openCreateRoute"
        >
          新增路由
        </button>
      </div>

      <div v-if="routesLoading" class="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-400">
        加载模型路由中…
      </div>
      <div v-else class="grid grid-cols-1 gap-3 xl:grid-cols-2">
        <article
          v-for="route in routes"
          :key="route.route_id"
          class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm"
        >
          <template v-if="routeEdits[route.route_id]">
            <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div class="text-sm font-semibold text-slate-900">{{ route.route_id }}</div>
                <div class="mt-0.5 flex flex-wrap gap-1.5 text-[10px]">
                  <span v-if="routeEdits[route.route_id].is_fallback" class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 font-semibold text-emerald-700">FALLBACK 兜底</span>
                  <span class="rounded-full border px-2 py-0.5 font-semibold" :class="routeEdits[route.route_id].is_enabled ? 'border-sky-200 bg-sky-50 text-sky-700' : 'border-slate-200 bg-slate-100 text-slate-500'">{{ routeEdits[route.route_id].is_enabled ? 'ENABLED' : 'DISABLED' }}</span>
                </div>
              </div>
              <div class="flex items-center gap-2">
                <button
                  class="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-60"
                  :disabled="savingRouteId === route.route_id"
                  @click="saveRoute(route)"
                >
                  {{ savingRouteId === route.route_id ? '保存中…' : '保存并热生效' }}
                </button>
                <button
                  v-if="!routeEdits[route.route_id].is_fallback"
                  class="rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-100"
                  @click="deleteRoute(route)"
                >
                  删除
                </button>
              </div>
            </div>
            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">展示名称</span>
                <input v-model="routeEdits[route.route_id].display_name" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs" />
              </label>
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">Adapter 模型名</span>
                <input v-model="routeEdits[route.route_id].adapter_model_name" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 font-mono text-xs" />
              </label>
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">Prompt 模式</span>
                <select v-model="routeEdits[route.route_id].prompt_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
                  <option value="FULL">FULL</option>
                  <option value="COMPACT_LORA">COMPACT_LORA</option>
                </select>
              </label>
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">引擎策略 engine_mode</span>
                <select v-model="routeEdits[route.route_id].engine_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
                  <option value="DSL">DSL</option>
                  <option value="S2SQL">S2SQL</option>
                  <option value="AUTO">AUTO</option>
                </select>
              </label>
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">自洽投票 sc_votes</span>
                <select v-model.number="routeEdits[route.route_id].sc_votes" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
                  <option :value="1">1x（关闭）</option>
                  <option :value="3">3x（OnePassSC 默认）</option>
                  <option :value="5">5x</option>
                </select>
              </label>
              <label class="text-xs text-slate-600">
                <span class="mb-1 block font-medium">业务域绑定（逗号分隔）</span>
                <input v-model="routeEdits[route.route_id].domainText" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs" placeholder="如 dom_limit, dom_credit_risk" />
              </label>
              <label class="text-xs text-slate-600 sm:col-span-2">
                <span class="mb-1 flex items-center justify-between font-medium">
                  <span>全局灰度权重</span>
                  <span class="font-mono text-blue-700">{{ routeEdits[route.route_id].traffic_weight }}</span>
                </span>
                <input
                  v-model.number="routeEdits[route.route_id].traffic_weight"
                  type="range"
                  min="0"
                  max="100"
                  step="1"
                  class="w-full accent-blue-600"
                />
              </label>
              <label class="text-xs text-slate-600 sm:col-span-2">
                <span class="mb-1 block font-medium">说明</span>
                <input v-model="routeEdits[route.route_id].description" class="w-full rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs" />
              </label>
            </div>
            <div class="mt-3 flex flex-wrap items-center gap-4">
              <label class="inline-flex items-center gap-2 text-xs text-slate-700">
                <input v-model="routeEdits[route.route_id].is_fallback" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
                设为兜底路由
              </label>
              <label class="inline-flex items-center gap-2 text-xs text-slate-700">
                <input v-model="routeEdits[route.route_id].is_enabled" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
                启用该路由
              </label>
            </div>
          </template>
        </article>
      </div>

      <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div class="mb-3 flex flex-wrap items-end justify-between gap-3">
          <div>
            <div class="text-sm font-semibold text-slate-800">线上 AB 指标聚合（model_version × engine_mode）</div>
            <div class="mt-0.5 text-[11px] text-slate-400">按模型版本 × 引擎策略 × Prompt 模式 × 投票路数分组统计请求量、成功率、点赞率、P95 延迟与平均 Token 消耗</div>
          </div>
          <div class="flex flex-wrap items-end gap-2">
            <label class="text-xs text-slate-600">
              <span class="mb-1 block font-medium">时间窗口</span>
              <select v-model.number="abDays" class="rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs">
                <option :value="7">近 7 天</option>
                <option :value="14">近 14 天</option>
                <option :value="30">近 30 天</option>
              </select>
            </label>
            <label class="text-xs text-slate-600">
              <span class="mb-1 block font-medium">业务域过滤</span>
              <input v-model="abDomain" class="w-32 rounded-lg border border-slate-200 px-2.5 py-1.5 text-xs" placeholder="可选 dom_product" />
            </label>
            <button
              class="rounded-lg bg-slate-800 px-3 py-2 text-xs font-medium text-white hover:bg-slate-900 disabled:opacity-60"
              :disabled="abLoading"
              @click="loadAbMetrics"
            >
              {{ abLoading ? '聚合中…' : '刷新指标' }}
            </button>
          </div>
        </div>

        <div v-if="!abRows.length" class="rounded-xl border border-dashed border-slate-300 p-8 text-center text-xs text-slate-400">
          当前时间窗口暂无线上审计请求数据
        </div>
        <div v-else class="space-y-4">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
            <div
              v-for="row in abRows"
              :key="`${row.model_version}-${row.engine_mode || 'DSL'}-${row.prompt_mode}-${row.sc_votes || 1}`"
              class="rounded-xl border border-slate-200 bg-slate-50/70 p-3"
            >
              <div class="flex flex-wrap items-center gap-2">
                <span class="text-sm font-semibold text-slate-900">{{ row.model_version }}</span>
                <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[10px] font-semibold text-violet-700">{{ row.engine_mode || 'DSL' }} · {{ row.sc_votes || 1 }}x</span>
                <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[10px] text-slate-600">{{ row.prompt_mode }}</span>
              </div>
              <div class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1.5 text-[11px] text-slate-600">
                <div>请求量：<strong class="text-slate-900">{{ row.request_count }}</strong></div>
                <div>成功率：<strong class="text-emerald-700">{{ formatPercent(row.success_rate) }}</strong></div>
                <div>点赞率：<strong class="text-blue-700">{{ formatPercent(row.like_rate) }}</strong></div>
                <div>P50：<strong>{{ Number(row.p50_latency_ms || 0).toFixed(1) }} ms</strong></div>
                <div>P95：<strong class="text-amber-700">{{ Number(row.p95_latency_ms || 0).toFixed(1) }} ms</strong></div>
                <div>Token 节省率：<strong class="text-emerald-700">{{ formatPercent(row.prompt_token_saving_rate) }}</strong></div>
                <div>平均 Prompt：<strong>{{ Number(row.avg_prompt_tokens || 0).toFixed(1) }} tok</strong></div>
                <div>平均完成：<strong>{{ Number(row.avg_completion_tokens || 0).toFixed(1) }} tok</strong></div>
              </div>
            </div>
          </div>
          <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
            <div class="rounded-xl border border-slate-200 p-3">
              <div class="mb-2 text-xs font-semibold text-slate-700">版本请求量分布</div>
              <div ref="abDistChartRef" class="h-64 w-full" />
            </div>
            <div class="rounded-xl border border-slate-200 p-3">
              <div class="mb-2 text-xs font-semibold text-slate-700">P95 延迟与平均 Token 消耗</div>
              <div ref="abPerfChartRef" class="h-64 w-full" />
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Tab 4：自动记忆审核箱（PENDING） -->
    <div v-if="subTab === 'memories'" class="space-y-4">
      <div class="flex flex-wrap items-end justify-between gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div>
          <div class="text-sm font-semibold text-slate-800">自动记忆审核箱（PENDING）</div>
          <div class="mt-1 text-[11px] text-slate-400">
            线上成功问答经 PII 脱敏后自动沉淀为 PENDING 候选记忆；审核通过后一键转正写入 meta_few_shot 并热刷新 cokeai 召回索引。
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

    <!-- 新增黄金用例弹窗 -->
    <div v-if="goldenModalOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4" @click.self="goldenModalOpen = false">
      <div class="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-2xl bg-white shadow-2xl">
        <header class="flex items-center justify-between border-b border-slate-200 px-5 py-3">
          <h3 class="text-sm font-semibold text-slate-900">{{ editingCaseId ? '编辑黄金用例' : '新增黄金用例' }}</h3>
          <button class="text-xs text-slate-500 hover:text-slate-900" @click="goldenModalOpen = false">关闭</button>
        </header>
        <div class="custom-scrollbar flex-1 space-y-3 overflow-y-auto p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <label class="text-xs text-slate-600">
              <span class="mb-1 block font-medium">业务域</span>
              <select v-model="goldenForm.domain_id" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
                <option v-for="domainId in domainIds" :key="domainId" :value="domainId">{{ domainId }}</option>
              </select>
            </label>
            <label class="text-xs text-slate-600">
              <span class="mb-1 block font-medium">切分</span>
              <select v-model="goldenForm.split" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
                <option value="TRAIN">TRAIN</option>
                <option value="EVAL">EVAL</option>
              </select>
            </label>
            <label class="text-xs text-slate-600">
              <span class="mb-1 block font-medium">状态</span>
              <select v-model="goldenForm.status" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
                <option value="DRAFT">DRAFT</option>
                <option value="VERIFIED">VERIFIED</option>
                <option value="ARCHIVED">ARCHIVED</option>
              </select>
            </label>
          </div>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">问句</span>
            <input v-model="goldenForm.question" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">标签（逗号分隔）</span>
            <input v-model="goldenForm.tagsText" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">期望 DSL（JSON）</span>
            <textarea v-model="goldenForm.expectedDslText" spellcheck="false" class="custom-scrollbar h-52 w-full resize-y rounded-xl border border-slate-300 bg-slate-950 p-3 font-mono text-xs text-emerald-200" />
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">上一轮 DSL（多轮追问可选）</span>
            <textarea v-model="goldenForm.previousDslText" spellcheck="false" class="custom-scrollbar h-28 w-full resize-y rounded-xl border border-slate-300 bg-slate-950 p-3 font-mono text-xs text-sky-200" />
          </label>
        </div>
        <footer class="flex justify-end gap-2 border-t border-slate-200 px-5 py-3">
          <button class="rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-600" @click="goldenModalOpen = false">取消</button>
          <button
            class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white disabled:opacity-60"
            :disabled="goldenSaving"
            @click="saveGolden"
          >
            {{ goldenSaving ? '保存中…' : '保存' }}
          </button>
        </footer>
      </div>
    </div>

    <!-- 导出 JSONL 弹窗 -->
    <div v-if="exportOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4" @click.self="exportOpen = false">
      <div class="w-full max-w-md rounded-2xl bg-white p-5 shadow-2xl">
        <h3 class="text-sm font-semibold text-slate-900">导出脱敏微调 JSONL</h3>
        <p class="mt-1 text-[11px] text-slate-500">
          导出前自动清洗手机号/身份证号/邮箱，并通过 cokeai /prompt/preview 生成与线上推理一致的 Prompt。
        </p>
        <div class="mt-4 space-y-3">
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">导出格式</span>
            <select v-model="exportForm.format" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="openai">OpenAI ChatML（messages）</option>
              <option value="sharegpt">ShareGPT（conversations）</option>
            </select>
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">Prompt 模式</span>
            <select v-model="exportForm.prompt_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="COMPACT_LORA">COMPACT_LORA</option>
              <option value="FULL">FULL</option>
            </select>
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">黄金集切分</span>
            <select v-model="exportForm.split" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="TRAIN">TRAIN</option>
              <option value="EVAL">EVAL</option>
            </select>
          </label>
          <label class="block text-xs text-slate-600">
            <span class="mb-1 block font-medium">业务域（可选，留空导出全部）</span>
            <input v-model="exportForm.domain_id" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" placeholder="如 dom_product" />
          </label>
        </div>
        <div class="mt-5 flex justify-end gap-2">
          <button class="rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-600" @click="exportOpen = false">取消</button>
          <button
            class="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-medium text-white disabled:opacity-60"
            :disabled="exporting"
            @click="submitExport"
          >
            {{ exporting ? '导出中…' : '下载 .jsonl' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 新增路由弹窗 -->
    <div v-if="createRouteOpen" class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4" @click.self="createRouteOpen = false">
      <div class="w-full max-w-2xl rounded-2xl bg-white p-5 shadow-2xl">
        <h3 class="text-sm font-semibold text-slate-900">新增模型路由</h3>
        <div class="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">route_id</span>
            <input v-model="newRoute.route_id" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs" placeholder="如 lora-credit-v2" />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">展示名称</span>
            <input v-model="newRoute.display_name" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">Adapter 模型名</span>
            <input v-model="newRoute.adapter_model_name" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs" />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">Prompt 模式</span>
            <select v-model="newRoute.prompt_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="FULL">FULL</option>
              <option value="COMPACT_LORA">COMPACT_LORA</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">引擎策略 engine_mode</span>
            <select v-model="newRoute.engine_mode" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option value="DSL">DSL</option>
              <option value="S2SQL">S2SQL</option>
              <option value="AUTO">AUTO</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">自洽投票 sc_votes</span>
            <select v-model.number="newRoute.sc_votes" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs">
              <option :value="1">1x（关闭）</option>
              <option :value="3">3x（OnePassSC）</option>
              <option :value="5">5x</option>
            </select>
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">全局灰度权重（0~100）</span>
            <input v-model.number="newRoute.traffic_weight" type="number" min="0" max="100" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
          <label class="text-xs text-slate-600">
            <span class="mb-1 block font-medium">业务域绑定（逗号分隔）</span>
            <input v-model="newRoute.domainText" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
          <label class="text-xs text-slate-600 sm:col-span-2">
            <span class="mb-1 block font-medium">说明</span>
            <input v-model="newRoute.description" class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs" />
          </label>
        </div>
        <div class="mt-3 flex flex-wrap gap-4">
          <label class="inline-flex items-center gap-2 text-xs text-slate-700">
            <input v-model="newRoute.is_fallback" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
            设为兜底路由
          </label>
          <label class="inline-flex items-center gap-2 text-xs text-slate-700">
            <input v-model="newRoute.is_enabled" type="checkbox" class="h-4 w-4 rounded border-slate-300 text-blue-600" />
            启用
          </label>
        </div>
        <div class="mt-5 flex justify-end gap-2">
          <button class="rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-600" @click="createRouteOpen = false">取消</button>
          <button class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white" @click="submitCreateRoute">创建并热生效</button>
        </div>
      </div>
    </div>
  </section>
</template>
