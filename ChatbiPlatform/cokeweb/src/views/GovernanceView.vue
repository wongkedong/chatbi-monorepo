<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { api } from '@/api/client'
import LineageGraph from '@/components/LineageGraph.vue'
import PageHeader from '@/components/PageHeader.vue'
import type {
  AlertChannelCreate,
  AlertChannelOut,
  AlertChannelUpdate,
  DatasourceOut,
  DomainOut,
  ImpactAssessmentRequest,
  ImpactAssessmentResponse,
  InspectionItemOut,
  InspectionObjectRow,
  InspectionRunOut,
  InspectionSummaryResponse,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(defineProps<{ active?: boolean }>(), { active: false })

type GovTab = 'inspection' | 'lineage' | 'channels'

const subTab = ref<GovTab>('inspection')
const tabOptions: Array<{ key: GovTab; label: string; desc: string }> = [
  { key: 'inspection', label: '三方言巡检健康看板', desc: 'PostgreSQL / MySQL / ClickHouse 只读巡检与熔断概览' },
  { key: 'lineage', label: '全链路血缘影响图谱', desc: '五级血缘图谱、重建索引与物理表/列变更影响模拟' },
  { key: 'channels', label: '治理告警通道配置', desc: 'IM 治理告警 Webhook 配置、熔断/恢复通知开关与测试' },
]

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
}

function statusBadgeClass(status?: string | null): string {
  const normalized = String(status || 'HEALTHY').toUpperCase()
  if (normalized === 'BROKEN') return 'border-rose-300 bg-rose-50 text-rose-700'
  if (normalized === 'WARNING') return 'border-amber-300 bg-amber-50 text-amber-700'
  return 'border-emerald-300 bg-emerald-50 text-emerald-700'
}

function statusLabel(status?: string | null): string {
  const normalized = String(status || 'HEALTHY').toUpperCase()
  if (normalized === 'BROKEN') return '熔断 BROKEN'
  if (normalized === 'WARNING') return '预警 WARNING'
  return '健康 HEALTHY'
}

function riskClass(level?: string | null): string {
  const normalized = String(level || 'LOW').toUpperCase()
  if (normalized === 'HIGH') return 'border-rose-300 bg-rose-50 text-rose-700'
  if (normalized === 'MEDIUM') return 'border-amber-300 bg-amber-50 text-amber-700'
  return 'border-emerald-300 bg-emerald-50 text-emerald-700'
}

function dialectLabel(dialect?: string | null): string {
  const value = String(dialect || '').toLowerCase()
  if (value === 'postgres') return 'PostgreSQL'
  if (value === 'mysql') return 'MySQL 8.0'
  if (value === 'clickhouse') return 'ClickHouse 24.8'
  return value || '-'
}

function dialectBadgeClass(dialect?: string | null): string {
  const value = String(dialect || '').toLowerCase()
  if (value === 'mysql') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (value === 'clickhouse') return 'border-emerald-200 bg-emerald-50 text-emerald-700'
  return 'border-sky-200 bg-sky-50 text-sky-700'
}

/* ----------------------------- Tab 1：巡检健康看板 ----------------------------- */

const summary = ref<InspectionSummaryResponse | null>(null)
const latestRun = ref<InspectionRunOut | null>(null)
const inspectionLoading = ref(false)
const runningInspection = ref(false)
const recheckingId = ref('')

const historyOpen = ref(false)
const historyLoading = ref(false)
const historyRuns = ref<InspectionRunOut[]>([])
const historyTotal = ref(0)
const historyPage = ref(1)
const historyPageSize = 10
const expandedRunId = ref('')

const dialectCards = computed(() => {
  const source = summary.value?.dialects || summary.value?.by_dialect || {}
  const lastTime =
    summary.value?.last_run?.finished_at ||
    latestRun.value?.finished_at ||
    null
  const meta: Array<{ key: string; label: string; accent: string; badge: string }> = [
    {
      key: 'postgres',
      label: 'PostgreSQL',
      accent: 'from-sky-500/10 to-blue-50',
      badge: 'border-sky-200 bg-sky-50 text-sky-700',
    },
    {
      key: 'mysql',
      label: 'MySQL 8.0',
      accent: 'from-amber-500/10 to-orange-50',
      badge: 'border-amber-200 bg-amber-50 text-amber-700',
    },
    {
      key: 'clickhouse',
      label: 'ClickHouse 24.8',
      accent: 'from-emerald-500/10 to-teal-50',
      badge: 'border-emerald-200 bg-emerald-50 text-emerald-700',
    },
  ]
  return meta.map((item) => {
    const entry = source[item.key]
    return {
      ...item,
      total: entry?.total_objects || 0,
      healthy: entry?.healthy_count || 0,
      warning: entry?.warning_count || 0,
      broken: entry?.broken_count || 0,
      last_inspected_at: lastTime,
    }
  })
})

const inspectionObjects = computed<InspectionObjectRow[]>(() =>
  ((summary.value?.objects || []) as InspectionObjectRow[]),
)

const latestItemByObject = computed<Record<string, InspectionItemOut>>(() => {
  const map: Record<string, InspectionItemOut> = {}
  for (const item of latestRun.value?.items || []) {
    map[item.object_id] = item
  }
  return map
})

const historyTotalPages = computed(() =>
  Math.max(1, Math.ceil(historyTotal.value / historyPageSize)),
)

function latestItemFor(objId: string): InspectionItemOut | null {
  return latestItemByObject.value[objId] || null
}

function affectedPoolsOf(item: InspectionItemOut | null): Record<string, unknown>[] {
  if (!item) return []
  if (Array.isArray(item.affected_pools) && item.affected_pools.length) {
    return item.affected_pools as Record<string, unknown>[]
  }
  if (Array.isArray(item.affected_pools_json)) {
    return item.affected_pools_json as Record<string, unknown>[]
  }
  return []
}

function affectedSubscriptionsOf(item: InspectionItemOut | null): unknown[] {
  if (!item) return []
  if (Array.isArray(item.affected_subscriptions) && item.affected_subscriptions.length) {
    return item.affected_subscriptions
  }
  if (Array.isArray(item.affected_subscriptions_json)) {
    return item.affected_subscriptions_json
  }
  return []
}

function affectedFormulaCount(item: InspectionItemOut | null): number {
  return affectedPoolsOf(item).filter((pool) => {
    if (!pool || typeof pool !== 'object') return false
    return (
      String(pool.node_type || '').toUpperCase() === 'FORMULA_POOL' ||
      String(pool.pool_kind || '').toUpperCase() === 'FORMULA'
    )
  }).length
}

function affectedPoolCount(item: InspectionItemOut | null): number {
  return affectedPoolsOf(item).length
}

function affectedSubCount(item: InspectionItemOut | null): number {
  return affectedSubscriptionsOf(item).length
}

async function loadInspection(): Promise<void> {
  inspectionLoading.value = true
  try {
    const [summaryData, runsData] = await Promise.all([
      api.getInspectionSummary(),
      api.listInspectionRuns(1, 1),
    ])
    summary.value = summaryData
    latestRun.value = runsData.runs?.[0] || null
  } catch (error) {
    showToast(`加载巡检概览失败：${errorMessage(error)}`, 'error')
  } finally {
    inspectionLoading.value = false
  }
}

async function runFullInspection(): Promise<void> {
  if (runningInspection.value) return
  runningInspection.value = true
  try {
    const result = await api.runInspection({ trigger_type: 'MANUAL' })
    showToast(
      `全量巡检完成：健康 ${result.healthy_count} / 预警 ${result.warning_count} / 熔断 ${result.broken_count}`,
    )
    await loadInspection()
    if (historyOpen.value) await loadHistory(1)
  } catch (error) {
    showToast(`全量巡检失败：${errorMessage(error)}`, 'error')
  } finally {
    runningInspection.value = false
  }
}

async function recheckObject(row: InspectionObjectRow): Promise<void> {
  if (recheckingId.value || runningInspection.value) return
  recheckingId.value = row.obj_id
  try {
    const result = await api.runInspection({
      object_id: row.obj_id,
      trigger_type: 'MANUAL',
    })
    const item = result.items?.[0]
    showToast(
      `复检完成：${row.obj_name || row.obj_id} → ${statusLabel(item?.curr_status || row.health_status)}`,
    )
    await loadInspection()
    if (historyOpen.value) await loadHistory(1)
  } catch (error) {
    showToast(`复检失败：${errorMessage(error)}`, 'error')
  } finally {
    recheckingId.value = ''
  }
}

async function loadHistory(page = historyPage.value): Promise<void> {
  historyLoading.value = true
  try {
    const data = await api.listInspectionRuns(page, historyPageSize)
    historyRuns.value = data.runs || []
    historyTotal.value = data.total || 0
    historyPage.value = data.page || page
  } catch (error) {
    showToast(`加载历史巡检失败：${errorMessage(error)}`, 'error')
  } finally {
    historyLoading.value = false
  }
}

function openHistory(): void {
  historyOpen.value = true
  expandedRunId.value = latestRun.value?.run_id || ''
  void loadHistory(1)
}

function closeHistory(): void {
  historyOpen.value = false
}

function toggleHistoryRun(runId: string): void {
  expandedRunId.value = expandedRunId.value === runId ? '' : runId
}

function changeHistoryPage(page: number): void {
  if (page < 1 || page > historyTotalPages.value) return
  void loadHistory(page)
}

/* ----------------------------- Tab 2：血缘图谱与影响模拟 ----------------------------- */

const domains = ref<DomainOut[]>([])
const datasources = ref<DatasourceOut[]>([])
const lineageMetaLoaded = ref(false)
const rebuildingLineage = ref(false)
const graphRef = ref<InstanceType<typeof LineageGraph> | null>(null)
const simulator = reactive({
  node_type: 'PHYSICAL_TABLE',
  node_id: '',
  column_name: '',
})
const simulatorTypes = [
  { value: 'PHYSICAL_TABLE', label: '物理表' },
  { value: 'DATA_OBJECT', label: '数据对象' },
  { value: 'FIELD_POOL', label: '语义字段（基础/公式）' },
]
const simulatorLoading = ref(false)
const simulatorError = ref('')
const simulatorResult = ref<ImpactAssessmentResponse | null>(null)

async function loadLineageMeta(): Promise<void> {
  if (lineageMetaLoaded.value) return
  try {
    const [domainData, dsData] = await Promise.all([
      api.listDomains(),
      api.listDatasources(),
    ])
    domains.value = domainData
    datasources.value = dsData
    lineageMetaLoaded.value = true
  } catch (error) {
    showToast(`加载业务域/数据源失败：${errorMessage(error)}`, 'error')
  }
}

async function rebuildLineageIndex(): Promise<void> {
  if (rebuildingLineage.value) return
  rebuildingLineage.value = true
  try {
    const result = await api.rebuildLineage()
    showToast(
      `血缘索引重建完成：节点 ${result.node_count} 个，边 ${result.edge_count} 条，耗时 ${result.duration_ms} ms`,
    )
    await graphRef.value?.reloadGraph()
  } catch (error) {
    showToast(`重建血缘索引失败：${errorMessage(error)}`, 'error')
  } finally {
    rebuildingLineage.value = false
  }
}

async function runImpactSimulator(): Promise<void> {
  if (simulatorLoading.value) return
  const nodeId = simulator.node_id.trim()
  if (!nodeId) {
    simulatorError.value = '请输入节点 ID'
    showToast('请输入节点 ID', 'error')
    return
  }
  simulatorLoading.value = true
  simulatorError.value = ''
  const payload: ImpactAssessmentRequest = {
    node_type: simulator.node_type,
    node_id: nodeId,
  }
  const column = simulator.column_name.trim()
  if (column) payload.column_name = column
  try {
    const result = await api.assessLineageImpact(payload)
    simulatorResult.value = result
    graphRef.value?.applyImpact(result)
    showToast(
      `影响评估完成：风险等级 ${result.risk_level}，波及 ${result.total_affected} 个节点`,
    )
  } catch (error) {
    simulatorError.value = errorMessage(error)
    showToast(`影响评估失败：${simulatorError.value}`, 'error')
  } finally {
    simulatorLoading.value = false
  }
}

/* ----------------------------- Tab 3：治理告警通道 ----------------------------- */

const channels = ref<AlertChannelOut[]>([])
const channelsLoading = ref(false)
const testingChannelId = ref('')
const togglingChannelId = ref('')
const channelTypeOptions = [
  { value: 'mock_webhook', label: 'Mock Webhook（本地接收槽）' },
  { value: 'wecom', label: '企业微信机器人' },
  { value: 'dingtalk', label: '钉钉机器人（HMAC 签名）' },
  { value: 'feishu', label: '飞书机器人' },
]

const channelModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  channel_id: '',
  form: {
    channel_name: '',
    channel_type: 'mock_webhook',
    webhook_url: '',
    sign_secret: '',
    notify_on_broken: true,
    notify_on_recovery: true,
    is_enabled: true,
  },
})

function channelTypeLabel(value: string): string {
  return channelTypeOptions.find((item) => item.value === value)?.label || value
}

function resetChannelForm(): void {
  channelModal.channel_id = ''
  channelModal.error = ''
  channelModal.form.channel_name = ''
  channelModal.form.channel_type = 'mock_webhook'
  channelModal.form.webhook_url = ''
  channelModal.form.sign_secret = ''
  channelModal.form.notify_on_broken = true
  channelModal.form.notify_on_recovery = true
  channelModal.form.is_enabled = true
}

async function loadChannels(): Promise<void> {
  channelsLoading.value = true
  try {
    channels.value = await api.listAlertChannels()
  } catch (error) {
    showToast(`加载告警通道失败：${errorMessage(error)}`, 'error')
  } finally {
    channelsLoading.value = false
  }
}

function openCreateChannel(): void {
  resetChannelForm()
  channelModal.mode = 'create'
  channelModal.form.webhook_url = 'http://127.0.0.1:8000/api/v1/im/mock-sink'
  channelModal.open = true
}

function openEditChannel(channel: AlertChannelOut): void {
  resetChannelForm()
  channelModal.mode = 'edit'
  channelModal.channel_id = channel.channel_id
  channelModal.form.channel_name = channel.channel_name
  channelModal.form.channel_type = channel.channel_type || 'mock_webhook'
  channelModal.form.notify_on_broken = Boolean(channel.notify_on_broken)
  channelModal.form.notify_on_recovery = Boolean(channel.notify_on_recovery)
  channelModal.form.is_enabled = Boolean(channel.is_enabled)
  channelModal.open = true
}

function closeChannelModal(): void {
  if (channelModal.saving) return
  channelModal.open = false
  channelModal.error = ''
}

async function saveChannel(): Promise<void> {
  if (channelModal.saving) return
  channelModal.error = ''
  const name = channelModal.form.channel_name.trim()
  if (!name) {
    channelModal.error = '请输入通道名称'
    return
  }
  const basePayload: AlertChannelCreate = {
    channel_name: name,
    channel_type: channelModal.form.channel_type,
    notify_on_broken: channelModal.form.notify_on_broken,
    notify_on_recovery: channelModal.form.notify_on_recovery,
    is_enabled: channelModal.form.is_enabled,
  }
  const webhook = channelModal.form.webhook_url.trim()
  const secret = channelModal.form.sign_secret.trim()
  if (webhook && webhook !== '******') basePayload.webhook_url = webhook
  if (secret && secret !== '******') basePayload.sign_secret = secret

  channelModal.saving = true
  try {
    if (channelModal.mode === 'create') {
      await api.createAlertChannel(basePayload)
      showToast('治理告警通道已创建，凭证已加密落库且接口掩码返回')
    } else {
      const updatePayload: AlertChannelUpdate = { ...basePayload }
      await api.updateAlertChannel(channelModal.channel_id, updatePayload)
      showToast('治理告警通道已更新')
    }
    channelModal.open = false
    await loadChannels()
  } catch (error) {
    channelModal.error = errorMessage(error)
  } finally {
    channelModal.saving = false
  }
}

async function toggleChannel(channel: AlertChannelOut): Promise<void> {
  if (togglingChannelId.value) return
  togglingChannelId.value = channel.channel_id
  try {
    const updated = await api.updateAlertChannel(channel.channel_id, {
      is_enabled: !channel.is_enabled,
    })
    showToast(updated.is_enabled ? '告警通道已启用' : '告警通道已停用')
    await loadChannels()
  } catch (error) {
    showToast(`切换告警通道状态失败：${errorMessage(error)}`, 'error')
  } finally {
    togglingChannelId.value = ''
  }
}

async function testChannel(channel: AlertChannelOut): Promise<void> {
  if (testingChannelId.value) return
  testingChannelId.value = channel.channel_id
  try {
    const result = await api.testAlertChannel(channel.channel_id)
    if (result.success) {
      showToast(`${result.message}（${result.status}）`)
    } else {
      showToast(`测试告警发送失败：${result.error || result.message || result.status}`, 'error')
    }
  } catch (error) {
    showToast(`测试告警失败：${errorMessage(error)}`, 'error')
  } finally {
    testingChannelId.value = ''
  }
}

async function deleteChannel(channel: AlertChannelOut): Promise<void> {
  if (!window.confirm(`确定删除治理告警通道「${channel.channel_name}」吗？`)) return
  try {
    await api.deleteAlertChannel(channel.channel_id)
    showToast('治理告警通道已删除')
    await loadChannels()
  } catch (error) {
    showToast(`删除告警通道失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 生命周期与 Tab 懒加载 ----------------------------- */

function ensureTabData(tab: GovTab = subTab.value): void {
  if (tab === 'inspection') void loadInspection()
  else if (tab === 'lineage') void loadLineageMeta()
  else void loadChannels()
}

function selectSubTab(tab: GovTab): void {
  subTab.value = tab
}

onMounted(() => {
  if (props.active) ensureTabData()
})

watch(
  () => props.active,
  (active) => {
    if (active) ensureTabData()
  },
)

watch(subTab, (tab) => {
  if (props.active) ensureTabData(tab)
})
</script>

<template>
  <div class="space-y-4">
    <PageHeader
      title="血缘与巡检治理中心"
      description="提供三方言只读健康巡检、五级全链路血缘影响图谱与治理告警通道，为元数据变更影响评估与故障定位提供可视化治理底座。"
    >
      <div class="flex flex-wrap items-center gap-1.5 rounded-xl bg-slate-100 p-1">
        <button
          v-for="tab in tabOptions"
          :key="tab.key"
          class="rounded-lg px-3 py-2 text-xs font-medium transition"
          :class="
            subTab === tab.key
              ? 'bg-white text-blue-700 shadow-sm'
              : 'text-slate-600 hover:text-slate-900'
          "
          @click="selectSubTab(tab.key)"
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

    <!-- Tab 1：三方言巡检健康看板 -->
    <div v-if="subTab === 'inspection'" class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="text-sm font-semibold text-slate-700">三方言对象健康概览</div>
        <div class="flex flex-wrap items-center gap-2">
          <button
            :disabled="runningInspection"
            class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            @click="runFullInspection"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M4 4v6h6M20 20v-6h-6M5.6 15A7 7 0 0019 9M18.4 9A7 7 0 005 15" />
            </svg>
            {{ runningInspection ? '巡检中…' : '立即全量巡检' }}
          </button>
          <button
            class="rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
            @click="openHistory"
          >
            历史巡检
          </button>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
        <div
          v-for="card in dialectCards"
          :key="card.key"
          class="rounded-2xl border border-slate-200 bg-gradient-to-br p-4 shadow-card"
          :class="card.accent"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="text-sm font-semibold text-slate-800">{{ card.label }}</span>
            <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="card.badge">
              {{ card.key }}
            </span>
          </div>
          <div class="mt-3 grid grid-cols-3 gap-2 text-center">
            <div class="rounded-xl bg-white/80 px-2 py-2">
              <div class="text-[10px] text-slate-500">对象总数</div>
              <div class="text-xl font-bold tabular-nums text-slate-800">{{ card.total }}</div>
            </div>
            <div class="rounded-xl bg-white/80 px-2 py-2">
              <div class="text-[10px] text-slate-500">健康数</div>
              <div class="text-xl font-bold tabular-nums text-emerald-600">{{ card.healthy }}</div>
            </div>
            <div class="rounded-xl bg-white/80 px-2 py-2">
              <div class="text-[10px] text-slate-500">熔断数</div>
              <div class="text-xl font-bold tabular-nums" :class="card.broken > 0 ? 'text-rose-600' : 'text-slate-500'">
                {{ card.broken }}
              </div>
            </div>
          </div>
          <div class="mt-3 flex items-center justify-between text-[11px] text-slate-500">
            <span>预警 {{ card.warning }} 个</span>
            <span>最近巡检：{{ formatTime(card.last_inspected_at) }}</span>
          </div>
        </div>
      </div>

      <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
          <div>
            <div class="text-sm font-semibold text-slate-800">数据对象巡检状态明细</div>
            <div class="mt-0.5 text-[11px] text-slate-400">
              共 {{ inspectionObjects.length }} 个对象 · 异常摘要、波及公式池/订阅数量来自最近一次巡检批次
            </div>
          </div>
          <button
            class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] text-slate-500 hover:text-slate-700 disabled:opacity-50"
            :disabled="inspectionLoading"
            @click="loadInspection"
          >
            {{ inspectionLoading ? '刷新中…' : '刷新概览' }}
          </button>
        </div>
        <div class="overflow-x-auto">
          <table class="min-w-full divide-y divide-slate-100 text-left text-xs">
            <thead class="bg-slate-50/80 text-[11px] uppercase tracking-wider text-slate-500">
              <tr>
                <th class="px-4 py-2.5 font-semibold">数据对象</th>
                <th class="px-4 py-2.5 font-semibold">方言 / 数据源</th>
                <th class="px-4 py-2.5 font-semibold">健康状态</th>
                <th class="px-4 py-2.5 font-semibold">错误摘要</th>
                <th class="px-4 py-2.5 font-semibold">波及池 / 订阅</th>
                <th class="px-4 py-2.5 font-semibold">最近巡检</th>
                <th class="px-4 py-2.5 text-right font-semibold">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="row in inspectionObjects" :key="row.obj_id" class="hover:bg-slate-50/70">
                <td class="px-4 py-3">
                  <div class="font-semibold text-slate-800">{{ row.obj_name || row.obj_id }}</div>
                  <div class="mt-0.5 font-mono text-[10px] text-slate-400">
                    {{ row.obj_id }} · {{ row.table_name || '-' }}
                  </div>
                </td>
                <td class="px-4 py-3">
                  <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="dialectBadgeClass(row.dialect)">
                    {{ dialectLabel(row.dialect) }}
                  </span>
                  <div class="mt-1 text-[11px] text-slate-500">{{ row.datasource_name || row.datasource_id || '-' }}</div>
                </td>
                <td class="px-4 py-3">
                  <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="statusBadgeClass(row.health_status)">
                    {{ statusLabel(row.health_status) }}
                  </span>
                </td>
                <td class="max-w-[280px] px-4 py-3">
                  <template v-if="row.health_status && row.health_status !== 'HEALTHY'">
                    <div class="font-mono text-[10px] font-semibold text-rose-600">
                      {{ latestItemFor(row.obj_id)?.error_code || 'ALERT' }}
                    </div>
                    <div class="mt-0.5 break-words text-[11px] leading-relaxed text-slate-600">
                      {{ row.health_message || latestItemFor(row.obj_id)?.error_detail || '-' }}
                    </div>
                    <div
                      v-if="(latestItemFor(row.obj_id)?.missing_columns || []).length"
                      class="mt-1 text-[10px] text-rose-600"
                    >
                      缺失列：{{ (latestItemFor(row.obj_id)?.missing_columns || []).join('、') }}
                    </div>
                  </template>
                  <span v-else class="text-[11px] text-slate-400">巡检通过</span>
                </td>
                <td class="px-4 py-3">
                  <div class="flex flex-wrap gap-1.5 text-[10px]">
                    <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-violet-700">
                      公式池 {{ affectedFormulaCount(latestItemFor(row.obj_id)) }}
                    </span>
                    <span class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700">
                      订阅 {{ affectedSubCount(latestItemFor(row.obj_id)) }}
                    </span>
                    <span
                      v-if="affectedPoolCount(latestItemFor(row.obj_id))"
                      class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-slate-600"
                    >
                      总池 {{ affectedPoolCount(latestItemFor(row.obj_id)) }}
                    </span>
                  </div>
                </td>
                <td class="px-4 py-3 text-[11px] text-slate-500">
                  {{ formatTime(row.last_inspected_at) }}
                </td>
                <td class="px-4 py-3 text-right">
                  <button
                    :disabled="recheckingId === row.obj_id || runningInspection"
                    class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-[11px] font-medium text-blue-700 transition hover:bg-blue-100 disabled:cursor-not-allowed disabled:opacity-50"
                    @click="recheckObject(row)"
                  >
                    {{ recheckingId === row.obj_id ? '复检中…' : '复检' }}
                  </button>
                </td>
              </tr>
              <tr v-if="inspectionObjects.length === 0">
                <td colspan="7" class="px-4 py-10 text-center text-xs text-slate-400">
                  {{ inspectionLoading ? '正在加载巡检概览…' : '暂无巡检对象数据' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Tab 2：全链路血缘影响图谱 -->
    <div v-if="subTab === 'lineage'" class="space-y-4">
      <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div class="text-sm font-semibold text-slate-800">五级全链路血缘影响图谱</div>
            <div class="mt-1 text-xs leading-relaxed text-slate-500">
              物理表 → 数据对象 → 基础语义字段 → 衍生公式池 → 订阅/收藏；基于 Vue Flow 交互画布，支持缩放拖拽、层次/自由布局切换、节点搜索居中、Focus 聚焦高亮与右下角缩略图；模拟器触发后直接在网图上高亮爆炸半径路径。
            </div>
          </div>
          <button
            :disabled="rebuildingLineage"
            class="inline-flex items-center gap-1.5 rounded-xl border border-indigo-200 bg-indigo-50 px-3.5 py-2 text-xs font-medium text-indigo-700 transition hover:bg-indigo-100 disabled:cursor-not-allowed disabled:opacity-50"
            @click="rebuildLineageIndex"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" stroke-linejoin="round" d="M4 4v6h6M20 20v-6h-6M5.6 15A7 7 0 0019 9M18.4 9A7 7 0 005 15" />
            </svg>
            {{ rebuildingLineage ? '重建中…' : '重建血缘索引' }}
          </button>
        </div>

        <div class="mt-4 rounded-xl border border-slate-200 bg-slate-50/70 p-3.5">
          <div class="text-xs font-semibold text-slate-700">物理表 / 列变更影响模拟器</div>
          <div class="mt-1 text-[11px] text-slate-400">
            输入节点类型、节点 ID（物理表可选填物理列名），模拟变更前置影响评估并同步高亮下方图谱。
          </div>
          <div class="mt-3 grid grid-cols-1 gap-2 md:grid-cols-[150px_1fr_200px_auto]">
            <select
              v-model="simulator.node_type"
              class="rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option v-for="item in simulatorTypes" :key="item.value" :value="item.value">
                {{ item.label }}
              </option>
            </select>
            <input
              v-model="simulator.node_id"
              placeholder="节点 ID，例如 ds_default_pg::dws_prod_val_daily 或 obj_prod_valuation"
              class="min-w-0 rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              @keydown.enter.prevent="runImpactSimulator"
            />
            <input
              v-model="simulator.column_name"
              placeholder="物理列名（可选）"
              class="min-w-0 rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              @keydown.enter.prevent="runImpactSimulator"
            />
            <button
              :disabled="simulatorLoading"
              class="rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
              @click="runImpactSimulator"
            >
              {{ simulatorLoading ? '评估中…' : '评估影响' }}
            </button>
          </div>
          <div v-if="simulatorError" class="mt-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ simulatorError }}
          </div>
          <div v-if="simulatorResult" class="mt-3 rounded-xl border border-slate-200 bg-white p-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2 text-xs">
                <span class="font-semibold text-slate-700">
                  {{ simulatorResult.node_type }} · {{ simulatorResult.node_id }}
                </span>
                <span v-if="simulatorResult.column_name" class="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                  {{ simulatorResult.column_name }}
                </span>
              </div>
              <span class="rounded-full border px-2.5 py-0.5 text-[11px] font-bold" :class="riskClass(simulatorResult.risk_level)">
                风险等级 {{ simulatorResult.risk_level }}
              </span>
            </div>
            <p class="mt-2 text-xs leading-relaxed text-slate-600">{{ simulatorResult.summary }}</p>
            <div class="mt-2 flex flex-wrap gap-1.5 text-[10px]">
              <span class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-indigo-700">
                数据对象 {{ (simulatorResult.affected_objects || []).length }}
              </span>
              <span class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-emerald-700">
                基础语义字段 {{ (simulatorResult.affected_field_pools || []).length }}
              </span>
              <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-violet-700">
                衍生公式池 {{ (simulatorResult.affected_formula_pools || []).length }}
              </span>
              <span class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700">
                定时订阅 {{ (simulatorResult.affected_subscriptions || []).length }}
              </span>
              <span class="rounded-full border border-pink-200 bg-pink-50 px-2 py-0.5 text-pink-700">
                收藏 {{ (simulatorResult.affected_favorites || []).length }}
              </span>
            </div>
            <div v-if="(simulatorResult.risk_reasons || []).length" class="mt-2 space-y-1">
              <div
                v-for="(reason, idx) in simulatorResult.risk_reasons"
                :key="idx"
                class="text-[11px] text-slate-500"
              >
                · {{ reason }}
              </div>
            </div>
          </div>
        </div>
      </div>

      <LineageGraph
        ref="graphRef"
        :domains="domains"
        :datasources="datasources"
        :active="props.active && subTab === 'lineage'"
      />
    </div>

    <!-- Tab 3：治理告警通道配置 -->
    <div v-if="subTab === 'channels'" class="space-y-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="text-sm font-semibold text-slate-700">治理告警通道</div>
          <div class="mt-0.5 text-[11px] text-slate-400">
            Webhook URL 与签名密钥复用 Fernet 加密存储，列表接口恒掩码返回；仅在健康状态跃迁时推送防风暴告警。
          </div>
        </div>
        <div class="flex items-center gap-2">
          <button
            class="rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
            :disabled="channelsLoading"
            @click="loadChannels"
          >
            {{ channelsLoading ? '刷新中…' : '刷新' }}
          </button>
          <button
            class="rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
            @click="openCreateChannel"
          >
            新增告警通道
          </button>
        </div>
      </div>

      <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
        <div class="overflow-x-auto">
          <table class="min-w-full divide-y divide-slate-100 text-left text-xs">
            <thead class="bg-slate-50/80 text-[11px] uppercase tracking-wider text-slate-500">
              <tr>
                <th class="px-4 py-2.5 font-semibold">通道名称</th>
                <th class="px-4 py-2.5 font-semibold">类型</th>
                <th class="px-4 py-2.5 font-semibold">Webhook URL</th>
                <th class="px-4 py-2.5 font-semibold">签名密钥</th>
                <th class="px-4 py-2.5 font-semibold">通知开关</th>
                <th class="px-4 py-2.5 font-semibold">启用状态</th>
                <th class="px-4 py-2.5 font-semibold">更新时间</th>
                <th class="px-4 py-2.5 text-right font-semibold">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="channel in channels" :key="channel.channel_id" class="hover:bg-slate-50/70">
                <td class="px-4 py-3">
                  <div class="font-semibold text-slate-800">{{ channel.channel_name }}</div>
                  <div class="mt-0.5 break-all font-mono text-[10px] text-slate-400">{{ channel.channel_id }}</div>
                </td>
                <td class="px-4 py-3">
                  <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700">
                    {{ channelTypeLabel(channel.channel_type) }}
                  </span>
                </td>
                <td class="px-4 py-3 font-mono text-[11px] text-slate-600">
                  {{ channel.webhook_url || '未配置' }}
                </td>
                <td class="px-4 py-3 font-mono text-[11px] text-slate-600">
                  {{ channel.sign_secret || '未配置' }}
                </td>
                <td class="px-4 py-3">
                  <div class="flex flex-wrap gap-1.5 text-[10px]">
                    <span
                      class="rounded-full border px-2 py-0.5"
                      :class="channel.notify_on_broken ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-slate-200 bg-slate-50 text-slate-400'"
                    >
                      熔断通知{{ channel.notify_on_broken ? '开' : '关' }}
                    </span>
                    <span
                      class="rounded-full border px-2 py-0.5"
                      :class="channel.notify_on_recovery ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-50 text-slate-400'"
                    >
                      恢复通知{{ channel.notify_on_recovery ? '开' : '关' }}
                    </span>
                  </div>
                </td>
                <td class="px-4 py-3">
                  <button
                    class="rounded-full border px-2.5 py-1 text-[10px] font-semibold transition disabled:opacity-50"
                    :class="channel.is_enabled ? 'border-emerald-300 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-50 text-slate-500'"
                    :disabled="togglingChannelId === channel.channel_id"
                    @click="toggleChannel(channel)"
                  >
                    {{ channel.is_enabled ? '启用中' : '已停用' }}
                  </button>
                </td>
                <td class="px-4 py-3 text-[11px] text-slate-500">{{ formatTime(channel.updated_at) }}</td>
                <td class="px-4 py-3">
                  <div class="flex flex-wrap justify-end gap-1.5">
                    <button
                      class="rounded-lg border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-[11px] font-medium text-emerald-700 transition hover:bg-emerald-100 disabled:opacity-50"
                      :disabled="testingChannelId === channel.channel_id"
                      @click="testChannel(channel)"
                    >
                      {{ testingChannelId === channel.channel_id ? '发送中…' : '发送测试告警' }}
                    </button>
                    <button
                      class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                      @click="openEditChannel(channel)"
                    >
                      编辑
                    </button>
                    <button
                      class="rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] font-medium text-rose-700 transition hover:bg-rose-100"
                      @click="deleteChannel(channel)"
                    >
                      删除
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="channels.length === 0">
                <td colspan="8" class="px-4 py-10 text-center text-xs text-slate-400">
                  {{ channelsLoading ? '正在加载告警通道…' : '暂未配置治理告警通道' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 历史巡检抽屉 -->
    <div
      v-if="historyOpen"
      class="fixed inset-0 z-40 bg-slate-900/30 backdrop-blur-[1px]"
      @click="closeHistory"
    ></div>
    <aside
      v-if="historyOpen"
      class="fixed inset-y-0 right-0 z-50 flex w-full max-w-2xl flex-col border-l border-slate-200 bg-white shadow-2xl"
    >
      <div class="flex items-center justify-between gap-2 border-b border-slate-200 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">历史巡检批次与明细</div>
          <div class="mt-0.5 text-[11px] text-slate-400">共 {{ historyTotal }} 个批次 · 第 {{ historyPage }} / {{ historyTotalPages }} 页</div>
        </div>
        <button
          class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-500 hover:text-slate-700"
          @click="closeHistory"
        >
          关闭
        </button>
      </div>
      <div class="custom-scrollbar min-h-0 flex-1 space-y-2.5 overflow-y-auto px-4 py-3.5">
        <div v-if="historyLoading" class="py-8 text-center text-xs text-slate-400">正在加载历史巡检…</div>
        <template v-else>
          <div
            v-for="run in historyRuns"
            :key="run.run_id"
            class="rounded-xl border border-slate-200 bg-white"
          >
            <button
              class="flex w-full flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 text-left"
              @click="toggleHistoryRun(run.run_id)"
            >
              <div>
                <div class="flex flex-wrap items-center gap-1.5 text-xs">
                  <span class="font-semibold text-slate-800">{{ run.trigger_type }}</span>
                  <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="run.broken_count > 0 ? 'border-rose-200 bg-rose-50 text-rose-700' : 'border-emerald-200 bg-emerald-50 text-emerald-700'">
                    健康 {{ run.healthy_count }} · 预警 {{ run.warning_count }} · 熔断 {{ run.broken_count }}
                  </span>
                  <span class="text-[10px] text-slate-400">对象 {{ run.total_objects }} · {{ run.duration_ms }} ms</span>
                </div>
                <div class="mt-1 break-all font-mono text-[10px] text-slate-400">
                  {{ run.run_id }} · {{ run.triggered_by || '-' }} · {{ formatTime(run.started_at) }}
                </div>
              </div>
              <span class="text-[11px] text-slate-400">
                {{ expandedRunId === run.run_id ? '收起明细' : '展开明细' }}
              </span>
            </button>
            <div v-if="expandedRunId === run.run_id" class="border-t border-slate-100 px-3.5 py-2.5">
              <div class="space-y-1.5">
                <div
                  v-for="item in run.items || []"
                  :key="item.item_id || `${item.object_id}-${item.checked_at}`"
                  class="rounded-lg border border-slate-100 bg-slate-50/70 px-3 py-2 text-[11px]"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="flex flex-wrap items-center gap-1.5">
                      <span class="font-semibold text-slate-700">{{ item.obj_name || item.object_id }}</span>
                      <span class="rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="statusBadgeClass(item.curr_status)">
                        {{ statusLabel(item.curr_status) }}
                      </span>
                      <span v-if="item.prev_status && item.prev_status !== item.curr_status" class="text-[10px] text-slate-400">
                        {{ item.prev_status }} → {{ item.curr_status }}
                      </span>
                    </div>
                    <span class="font-mono text-[10px] text-slate-400">{{ item.latency_ms ?? 0 }} ms</span>
                  </div>
                  <div v-if="item.error_code && item.error_code !== 'OK'" class="mt-1 text-rose-600">
                    {{ item.error_code }}：{{ item.error_detail || '-' }}
                  </div>
                  <div v-if="item.missing_columns && item.missing_columns.length" class="mt-1 text-rose-600">
                    缺失列：{{ item.missing_columns.join('、') }}
                  </div>
                  <div class="mt-1 flex flex-wrap gap-1.5 text-[10px] text-slate-500">
                    <span>公式池 {{ affectedFormulaCount(item) }}</span>
                    <span>订阅 {{ affectedSubCount(item) }}</span>
                    <span>{{ formatTime(item.checked_at) }}</span>
                  </div>
                </div>
                <div v-if="!(run.items || []).length" class="text-[11px] text-slate-400">该批次无巡检明细</div>
              </div>
            </div>
          </div>
          <div v-if="historyRuns.length === 0" class="py-8 text-center text-xs text-slate-400">暂无历史巡检批次</div>
        </template>
      </div>
      <div class="flex items-center justify-between border-t border-slate-200 px-4 py-2.5 text-xs">
        <button
          class="rounded-lg border border-slate-200 px-3 py-1.5 text-slate-600 disabled:opacity-40"
          :disabled="historyPage <= 1 || historyLoading"
          @click="changeHistoryPage(historyPage - 1)"
        >
          上一页
        </button>
        <span class="text-slate-400">第 {{ historyPage }} / {{ historyTotalPages }} 页</span>
        <button
          class="rounded-lg border border-slate-200 px-3 py-1.5 text-slate-600 disabled:opacity-40"
          :disabled="historyPage >= historyTotalPages || historyLoading"
          @click="changeHistoryPage(historyPage + 1)"
        >
          下一页
        </button>
      </div>
    </aside>

    <!-- 告警通道编辑弹窗 -->
    <div
      v-if="channelModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-[1px]"
      @click.self="closeChannelModal"
    >
      <div class="w-full max-w-lg overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-4 py-3">
          <div class="text-sm font-semibold text-slate-800">
            {{ channelModal.mode === 'create' ? '新增治理告警通道' : '编辑治理告警通道' }}
          </div>
          <button class="text-xs text-slate-400 hover:text-slate-600" @click="closeChannelModal">关闭</button>
        </div>
        <div class="space-y-3 px-4 py-3.5">
          <div>
            <label class="text-[11px] font-semibold text-slate-500">通道名称</label>
            <input
              v-model="channelModal.form.channel_name"
              placeholder="例如：生产治理告警群"
              class="mt-1 w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            />
          </div>
          <div>
            <label class="text-[11px] font-semibold text-slate-500">通道类型</label>
            <select
              v-model="channelModal.form.channel_type"
              class="mt-1 w-full rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option v-for="item in channelTypeOptions" :key="item.value" :value="item.value">
                {{ item.label }}
              </option>
            </select>
          </div>
          <div>
            <label class="text-[11px] font-semibold text-slate-500">Webhook URL</label>
            <input
              v-model="channelModal.form.webhook_url"
              :placeholder="channelModal.mode === 'edit' ? '留空则保持原 URL 不变（当前为掩码）' : 'https://...'"
              class="mt-1 w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            />
          </div>
          <div>
            <label class="text-[11px] font-semibold text-slate-500">签名密钥（可选）</label>
            <input
              v-model="channelModal.form.sign_secret"
              type="password"
              :placeholder="channelModal.mode === 'edit' ? '留空则保持原密钥不变（当前为掩码）' : '钉钉等渠道签名密钥'"
              class="mt-1 w-full rounded-lg border border-slate-200 px-2.5 py-2 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            />
            <div class="mt-1 text-[10px] text-slate-400">
              URL 与密钥使用 Fernet 加密落库，保存后接口仅返回掩码 ******
            </div>
          </div>
          <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <label class="flex items-center gap-2 rounded-lg border border-slate-200 px-2.5 py-2 text-[11px] text-slate-600">
              <input v-model="channelModal.form.notify_on_broken" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
              熔断时通知
            </label>
            <label class="flex items-center gap-2 rounded-lg border border-slate-200 px-2.5 py-2 text-[11px] text-slate-600">
              <input v-model="channelModal.form.notify_on_recovery" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
              恢复时通知
            </label>
            <label class="flex items-center gap-2 rounded-lg border border-slate-200 px-2.5 py-2 text-[11px] text-slate-600">
              <input v-model="channelModal.form.is_enabled" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
              启用通道
            </label>
          </div>
          <div v-if="channelModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ channelModal.error }}
          </div>
        </div>
        <div class="flex items-center justify-end gap-2 border-t border-slate-100 px-4 py-3">
          <button
            class="rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-600 hover:text-slate-800 disabled:opacity-50"
            :disabled="channelModal.saving"
            @click="closeChannelModal"
          >
            取消
          </button>
          <button
            class="rounded-xl bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="channelModal.saving"
            @click="saveChannel"
          >
            {{ channelModal.saving ? '保存中…' : '保存通道' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
