<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import {
  Calculator,
  ChevronDown,
  ClipboardCheck,
  Clock3,
  Code2,
  Copy,
  Database,
  Pencil,
  ShieldCheck,
} from 'lucide-vue-next'
import type {
  CaliberCard,
  EditableFilter,
  EntityPath,
  ExecutionStep,
  MasterMatch,
  TriggeredBusinessRule,
  ValueGroundingResult,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(
  defineProps<{
    card: CaliberCard | null
    durationMs?: number | null
    traceId?: string
    dsl?: Record<string, unknown> | null
    rerunning?: boolean
    cacheHit?: boolean
    debugSql?: string | null
    maskedColumns?: string[]
    executionSteps?: ExecutionStep[]
    engineMode?: string
    scVotes?: number
    parsedS2sql?: string | null
    correctedS2sql?: string | null
    scConsensusScore?: number | null
    ruleCorrections?: string[]
  }>(),
  {
    durationMs: null,
    traceId: '',
    dsl: null,
    rerunning: false,
    cacheHit: false,
    debugSql: '',
    maskedColumns: () => [],
    executionSteps: () => [],
    engineMode: 'DSL',
    scVotes: 1,
    parsedS2sql: null,
    correctedS2sql: null,
    scConsensusScore: null,
    ruleCorrections: () => [],
  },
)

const emit = defineEmits<{
  (
    event: 'rerun',
    value: { dsl: Record<string, unknown>; reason: 'CAPSULE_EDIT' },
  ): void
}>()

type EditTarget = 'time' | 'limit' | number | null

const POOL_LABELS: Record<string, string> = {
  pool_prod_code: '产品代码',
  pool_prod_name: '产品名称',
  pool_prod_type: '产品类型',
  pool_holding_share: '持仓份额',
  pool_trade_date: '交易日期',
  pool_risk_level: '风险等级',
  pool_manager_name: '基金经理',
  pool_nav: '单位净值',
  pool_aum: '资产规模',
  pool_return_1m: '近1月收益率',
  pool_return_ytd: '今年以来收益率',
  pool_max_drawdown: '最大回撤',
  pool_limit_name: '限额名称',
  pool_limit_cap: '限额上限',
  pool_used_exposure: '已用敞口',
  pool_limit_usage_rate: '限额使用率',
  pool_limit_date: '统计日期',
  pool_mysql_issuer_name: '发行人名称',
  pool_mysql_ext_rating: '外部评级',
  pool_mysql_credit_exposure: '信用敞口',
  pool_mysql_var95: 'VaR95',
  pool_ck_desk: '交易台',
  pool_ck_prod_code: '产品代码',
  pool_ck_trade_amount: '成交金额',
  pool_ck_trade_date: '交易日期',
  pool_ck_inflow: '资金流入',
  pool_ck_outflow: '资金流出',
  pool_ck_flow_ratio: '流入覆盖倍数',
  pool_calc_nav: '单位净值推算',
  pool_avg_excess_return: '平均超额收益',
  pool_net_inflow_ratio: '净流入占比',
}

const OP_LABELS: Record<string, string> = {
  EQ: '=',
  NEQ: '≠',
  GT: '>',
  GTE: '≥',
  LT: '<',
  LTE: '≤',
  IN: '∈',
  NOT_IN: '∉',
  LIKE: '包含',
  BETWEEN: '区间',
  IS_NULL: '为空',
}

const FORMULA_HINTS: Record<string, string> = {
  pool_calc_nav: '资产规模 ÷ 持仓份额（推算单位净值）',
  pool_limit_usage_rate: '已用敞口 ÷ 限额上限 × 100%',
  pool_avg_excess_return: '近1月收益率与业绩基准收益之差的均值',
  pool_net_inflow_ratio: '净流入 ÷ 资金流入 × 100%',
  pool_ck_flow_ratio: '资金流入 ÷ 资金流出',
}

const editTarget = ref<EditTarget>(null)
const isExpanded = ref(false)
const expertOpen = ref(false)
const expertTab = ref<'classic' | 'evolution'>('classic')
const draftError = ref('')
const s2sqlEvolutionActive = computed(
  () =>
    String(props.engineMode || '').toUpperCase() === 'S2SQL' ||
    Boolean(props.parsedS2sql || props.correctedS2sql) ||
    props.scConsensusScore !== null && props.scConsensusScore !== undefined,
)
const consensusVotesText = computed(() => {
  const score = props.scConsensusScore
  if (score === null || score === undefined || Number.isNaN(Number(score))) return ''
  const total = Math.max(1, Number(props.scVotes || 1))
  const votes = Math.max(0, Math.min(total, Math.round(Number(score) * total)))
  return `${votes}/${total} 共识`
})
const consensusPercentText = computed(() => {
  const score = props.scConsensusScore
  if (score === null || score === undefined || Number.isNaN(Number(score))) return ''
  return `${Math.round(Number(score) * 100)}%`
})
watch(
  () => [props.engineMode, props.parsedS2sql, props.correctedS2sql, props.scConsensusScore],
  () => {
    if (s2sqlEvolutionActive.value) expertTab.value = 'evolution'
  },
  { immediate: true },
)
const editValues = reactive<Record<number, string>>({})
const timeStart = ref('')
const timeEnd = ref('')
const relativeValue = ref('')
const limitValue = ref('1000')

function formatSources(card: CaliberCard | null): string {
  if (!card || !card.sources || card.sources.length === 0) return '未返回来源对象'
  return card.sources.join('、')
}

const dialectCode = computed(() =>
  String(props.card?.dialect || 'postgres').trim().toUpperCase(),
)

const dialectBadgeClass = computed(() =>
  String(props.card?.dialect || 'postgres').trim().toLowerCase() === 'clickhouse'
    ? 'border-amber-200 bg-amber-50 text-amber-800'
    : String(props.card?.dialect || 'postgres').trim().toLowerCase() === 'mysql'
      ? 'border-sky-200 bg-sky-50 text-sky-800'
      : 'border-cyan-200 bg-cyan-50 text-cyan-800',
)

const editableFilters = computed<EditableFilter[]>(() => {
  const list = props.card?.editable_filters
  return Array.isArray(list) ? list : []
})

const dslConditions = computed<Array<Record<string, unknown>>>(() => {
  const filters = props.dsl?.filters
  if (!filters || typeof filters !== 'object') return []
  const conditions = (filters as { conditions?: unknown }).conditions
  if (!Array.isArray(conditions)) return []
  return conditions.filter(
    (item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object',
  )
})

const timeRange = computed<Record<string, unknown> | null>(() => {
  const raw = props.dsl?.time_range
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    return raw as Record<string, unknown>
  }
  return null
})

const timeRangeType = computed(() => String(timeRange.value?.type || '').toUpperCase())

const timePoolId = computed(() => {
  if (typeof timeRange.value?.time_pool_id === 'string') return timeRange.value.time_pool_id
  const cardRange = props.card?.time_range
  if (cardRange && typeof cardRange === 'object') {
    const poolId = (cardRange as Record<string, unknown>).pool_id
    if (typeof poolId === 'string' && poolId) return poolId
  }
  return ''
})

const timeChipLabel = computed(() => {
  const card = props.card
  const date = card?.effective_date || ''
  const tr = timeRange.value
  if (!tr) return date ? `截至 ${date}` : '未限定时间'
  const type = timeRangeType.value
  if (type === 'LATEST') return `最新交易日${date ? ` · ${date}` : ''}`
  if (type === 'RELATIVE') {
    const unit = String(tr.relative_unit || '')
    const unitLabel = unit === 'TRADING_DAY' ? '交易日' : unit === 'MONTH' ? '个月' : '天'
    return `近 ${tr.relative_value ?? ''} ${unitLabel}`.trim()
  }
  if (type === 'YTD') return `今年以来${date ? ` · ${date}` : ''}`
  if (type === 'ABSOLUTE') return `${tr.start_date || ''} ~ ${tr.end_date || ''}`
  return date || '未限定时间'
})

const limitChipLabel = computed(() => {
  const raw = Number(props.dsl?.limit ?? props.card?.limit ?? 1000)
  if (!Number.isFinite(raw) || raw <= 0) return ''
  return raw <= 100 ? `Top ${raw}` : `返回上限 ${raw} 行`
})

interface FilterChip {
  index: number
  poolId: string
  label: string
  display: string
}

const filterChips = computed<FilterChip[]>(() => {
  const appliedList = props.card?.applied_filters || []
  return dslConditions.value.map((condition, index) => {
    const editable =
      editableFilters.value.find((item) => Number(item.filter_index ?? index) === index) ||
      editableFilters.value.find((item) => item.pool_id === condition.pool_id)
    const applied = appliedList.find((item) => item.pool_id === condition.pool_id)
    const poolId = String(condition.pool_id || editable?.pool_id || applied?.pool_id || '')
    const label = String(
      editable?.pool_name || applied?.pool_name || POOL_LABELS[poolId] || poolId.replace(/^pool_/, ''),
    )
    const op = String(condition.op || editable?.op || applied?.op || 'EQ')
    const conditionValues = Array.isArray(condition.value)
      ? condition.value
      : Array.isArray(editable?.value)
        ? editable.value
        : Array.isArray(editable?.values)
          ? editable.values
          : []
    const originalValues =
      applied && Array.isArray(applied.original_values) && applied.original_values.length
        ? applied.original_values
        : conditionValues
    const original = originalValues.map((item) => String(item)).join('、')
    const translated = (applied?.translated_values || []).map((item) => String(item)).join('、')
    let display = `${label} ${OP_LABELS[op] || '='} ${original}`
    if (translated && translated !== original) display += ` → ${translated}`
    return { index, poolId, label, display: display.trim() }
  })
})

const formulaHints = computed<Array<{ poolId: string; name: string; formula: string }>>(() => {
  const select = props.dsl?.select
  if (!Array.isArray(select)) return []
  const result: Array<{ poolId: string; name: string; formula: string }> = []
  for (const item of select) {
    if (!item || typeof item !== 'object') continue
    const poolId = String((item as { pool_id?: unknown }).pool_id || '')
    if (!FORMULA_HINTS[poolId]) continue
    if (result.some((entry) => entry.poolId === poolId)) continue
    result.push({
      poolId,
      name: POOL_LABELS[poolId] || poolId,
      formula: FORMULA_HINTS[poolId],
    })
  }
  return result
})

const waterlineNotes = computed(() =>
  (props.card?.notes || []).filter((note) => String(note).includes('水位线对齐')),
)
const otherNotes = computed(() =>
  (props.card?.notes || []).filter((note) => !String(note).includes('水位线对齐')),
)
const semiAdditiveNotes = computed(() => props.card?.semi_additive_notes || [])
const joinExplanations = computed(() => {
  const list = props.card?.join_explanations
  if (!Array.isArray(list)) return []
  return list.filter((item) => item && typeof item.human_text === 'string' && item.human_text.trim())
})

const triggeredRules = computed<TriggeredBusinessRule[]>(() => {
  const list = props.card?.triggered_rules
  if (!Array.isArray(list)) return []
  return list.filter(
    (item): item is TriggeredBusinessRule => Boolean(item) && typeof item === 'object',
  )
})

const caliberSummary = computed(() => {
  const entity =
    String(props.card?.domain_name || '').trim() ||
    (props.card?.sources?.length ? props.card.sources.join(' / ') : '业务实体')
  const rulesText = `${triggeredRules.value.length} 条规则`
  return `${entity} · ${timeChipLabel.value} · ${rulesText}`
})

const RULE_TYPE_LABELS: Record<string, string> = {
  NAMED_FILTER: '命名筛选',
  DEFAULT_SCOPE: '默认口径',
  TERM_CONVENTION: '术语口径',
}

function ruleTypeLabel(rule: TriggeredBusinessRule): string {
  const type = String(rule.rule_type || '').toUpperCase()
  return RULE_TYPE_LABELS[type] || String(rule.type_label || '') || type || '业务口径'
}

function ruleBadgeClass(rule: TriggeredBusinessRule): string {
  const type = String(rule.rule_type || '').toUpperCase()
  if (type === 'NAMED_FILTER') {
    return 'border-blue-200 bg-blue-50 text-blue-700'
  }
  if (type === 'DEFAULT_SCOPE') {
    return 'border-violet-200 bg-violet-50 text-violet-700'
  }
  return 'border-teal-200 bg-teal-50 text-teal-700'
}

const joinStrategy = computed<string>(() => {
  const raw = String(props.card?.join_strategy || '').trim().toUpperCase()
  if (raw === 'SMART_0_JOIN' || raw === 'ANCHOR_JOIN' || raw === 'MULTI_ENTITY_JOIN') {
    return raw
  }
  return props.card?.is_downgraded ? 'SMART_0_JOIN' : 'ANCHOR_JOIN'
})

const joinStrategyLabel = computed(() => {
  if (joinStrategy.value === 'SMART_0_JOIN') return '智能 0-JOIN（单表直查）'
  if (joinStrategy.value === 'MULTI_ENTITY_JOIN') return '跨实体安全关联'
  return '主表 Anchor 锚定关联'
})

const joinStrategyBadgeClass = computed(() =>
  joinStrategy.value === 'SMART_0_JOIN'
    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
    : joinStrategy.value === 'MULTI_ENTITY_JOIN'
      ? 'border-sky-200 bg-sky-50 text-sky-700'
      : 'border-indigo-200 bg-indigo-50 text-indigo-700',
)

const joinStrategyReason = computed(() => {
  const reason = String(props.card?.join_strategy_reason || '').trim()
  if (reason) return reason
  return joinStrategy.value === 'SMART_0_JOIN'
    ? '已启用智能单表优化，免除主表冗余关联'
    : '已自动锚定主表并应用安全关联'
})

const entityPaths = computed<EntityPath[]>(() => {
  const list = props.card?.entity_paths
  if (!Array.isArray(list)) return []
  return list
    .filter((item): item is EntityPath => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      source_entity: String(item.source_entity || ''),
      relation_label: String(item.relation_label || '关联'),
      target_entity: String(item.target_entity || ''),
      cardinality: item.cardinality ? String(item.cardinality) : '',
    }))
    .filter((item) => item.source_entity && item.target_entity)
})

const valueGrounding = computed<ValueGroundingResult>(() => {
  const raw = props.card?.value_grounding
  if (!raw || typeof raw !== 'object') {
    return { dict_matches: [], master_matches: [] }
  }
  return {
    dict_matches: Array.isArray(raw.dict_matches) ? raw.dict_matches : [],
    master_matches: Array.isArray(raw.master_matches) ? raw.master_matches : [],
  }
})

const dictMatches = computed(() => valueGrounding.value.dict_matches || [])
const masterMatches = computed(() => valueGrounding.value.master_matches || [])
const hasValueGrounding = computed(
  () => dictMatches.value.length > 0 || masterMatches.value.length > 0,
)

function masterRoleText(match: MasterMatch): string {
  const role = String(match.resolved_role_label || '').trim()
  if (role) return role
  const candidates = (match.ambiguous_roles || [])
    .map((item) => String(item.label || item.pool_id || '').trim())
    .filter(Boolean)
  return candidates.length ? `待确认角色（${candidates.join('、')}）` : '待确认角色'
}
const masterPermissionText = computed(() =>
  !props.card?.rls_scope || props.card.rls_scope === 'ALL'
    ? '全量数据权限（当前角色规则放行）'
    : `已注入 RLS 行级隔离：${props.card.rls_scope}`,
)

const canEditTime = computed(() => Boolean(props.dsl && timeRange.value))
const canEditLimit = computed(() => Boolean(props.dsl))
const canEditAny = computed(
  () => Boolean(props.dsl) && (canEditTime.value || canEditLimit.value || filterChips.value.length > 0),
)

const maxStepLatency = computed(() =>
  Math.max(1, ...props.executionSteps.map((step) => Math.max(0, Number(step.latency_ms) || 0))),
)

function stepBarWidth(step: ExecutionStep): string {
  const value = Math.max(0, Number(step.latency_ms) || 0)
  return `${Math.max(4, Math.round((value / maxStepLatency.value) * 100))}%`
}

function valuesToText(values: unknown[] | undefined): string {
  return (values || []).map((item) => String(item)).join(', ')
}

function initDraft(): void {
  draftError.value = ''
  editTarget.value = null
  for (const key of Object.keys(editValues)) delete editValues[Number(key)]
  dslConditions.value.forEach((condition, index) => {
    const editable =
      editableFilters.value.find((item) => Number(item.filter_index ?? index) === index) ||
      editableFilters.value.find((item) => item.pool_id === condition.pool_id)
    const rawValues = editable
      ? Array.isArray(editable.value)
        ? editable.value
        : Array.isArray(editable.values)
          ? editable.values
          : []
      : Array.isArray(condition.value)
        ? condition.value
        : []
    editValues[index] = valuesToText(rawValues)
  })
  editableFilters.value.forEach((filter) => {
    const index = Number(filter.filter_index ?? 0)
    if (editValues[index] === undefined) {
      const rawValues = Array.isArray(filter.value)
        ? filter.value
        : Array.isArray(filter.values)
          ? filter.values
          : []
      editValues[index] = valuesToText(rawValues)
    }
  })

  const tr = timeRange.value
  let start = typeof tr?.start_date === 'string' ? tr.start_date : ''
  let end = typeof tr?.end_date === 'string' ? tr.end_date : ''
  if (!start && !end && typeof props.card?.effective_date === 'string') {
    const effective = props.card.effective_date
    if (effective.includes(' ~ ')) {
      const parts = effective.split(' ~ ')
      start = parts[0] || ''
      end = parts[1] || start
    } else if (/^\d{4}-\d{2}-\d{2}$/.test(effective)) {
      start = effective
      end = effective
    }
  }
  timeStart.value = start
  timeEnd.value = end
  const rel = tr?.relative_value
  relativeValue.value = rel !== null && rel !== undefined ? String(rel) : ''

  const limit = Number(props.dsl?.limit ?? props.card?.limit ?? 1000)
  limitValue.value = String(Number.isFinite(limit) && limit > 0 ? Math.trunc(limit) : 1000)
}

watch(
  () => [props.card, props.dsl],
  () => {
    initDraft()
  },
  { immediate: true, deep: true },
)

function openEditor(target: EditTarget): void {
  if (props.rerunning) return
  draftError.value = ''
  if (typeof target === 'number' && editValues[target] === undefined) {
    const condition = dslConditions.value[target]
    editValues[target] = valuesToText(
      condition && Array.isArray(condition.value)
        ? (condition.value as unknown[])
        : undefined,
    )
  }
  editTarget.value = editTarget.value === target ? null : target
}

function parseEditedValues(text: string): unknown[] {
  return text
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
    .map((item) => {
      if (/^-?\d+$/.test(item)) return Number(item)
      if (/^-?\d+\.\d+$/.test(item)) return Number(item)
      return item
    })
}

function cloneDsl(): Record<string, unknown> | null {
  if (!props.dsl) return null
  try {
    return JSON.parse(JSON.stringify(props.dsl)) as Record<string, unknown>
  } catch {
    return null
  }
}

function submitRerun(cloned: Record<string, unknown>): void {
  draftError.value = ''
  editTarget.value = null
  emit('rerun', { dsl: cloned, reason: 'CAPSULE_EDIT' })
}

function applyTimeEdit(): void {
  const cloned = cloneDsl()
  if (!cloned) return
  const poolId = timePoolId.value
  if (!poolId) {
    draftError.value = '当前查询缺少时间轴语义字段，无法微调时间口径'
    return
  }
  const nextTime: Record<string, unknown> =
    timeRange.value && typeof timeRange.value === 'object'
      ? { ...timeRange.value }
      : {
          time_pool_id: poolId,
          type: 'LATEST',
          relative_unit: null,
          relative_value: null,
          start_date: null,
          end_date: null,
        }
  if (timeRangeType.value === 'RELATIVE') {
    const numeric = Number(relativeValue.value)
    if (!Number.isFinite(numeric) || numeric <= 0) {
      draftError.value = '相对时间数值必须为正整数'
      return
    }
    nextTime.type = 'RELATIVE'
    nextTime.time_pool_id = poolId
    nextTime.relative_value = Math.trunc(numeric)
  } else {
    const start = timeStart.value.trim()
    const end = timeEnd.value.trim()
    if (!start || !end) {
      draftError.value = '时间胶囊的起止日期均不能为空'
      return
    }
    nextTime.type = 'ABSOLUTE'
    nextTime.time_pool_id = poolId
    nextTime.start_date = start
    nextTime.end_date = end
    nextTime.relative_unit = null
    nextTime.relative_value = null
  }
  cloned.time_range = nextTime
  submitRerun(cloned)
}

function restoreLatestTime(): void {
  const cloned = cloneDsl()
  if (!cloned) return
  const poolId = timePoolId.value
  const cardPool =
    props.card?.time_range && typeof props.card.time_range === 'object'
      ? String((props.card.time_range as Record<string, unknown>).pool_id || '')
      : ''
  const resolvedPool = poolId || cardPool || 'pool_trade_date'
  cloned.time_range = {
    time_pool_id: resolvedPool,
    type: 'LATEST',
    relative_unit: null,
    relative_value: null,
    start_date: null,
    end_date: null,
  }
  submitRerun(cloned)
}

function applyFilterEdit(index: number): void {
  const cloned = cloneDsl()
  if (!cloned) return
  const filters = cloned.filters as
    | { conditions?: Array<Record<string, unknown>>; [key: string]: unknown }
    | undefined
  const condition = filters?.conditions?.[index]
  if (!condition) {
    draftError.value = '当前筛选条件不存在，无法微调'
    return
  }
  const parsed = parseEditedValues(editValues[index] ?? '')
  if (parsed.length === 0) {
    draftError.value = '筛选条件的值不能为空'
    return
  }
  condition.value = parsed
  submitRerun(cloned)
}

function applyLimitEdit(): void {
  const cloned = cloneDsl()
  if (!cloned) return
  const numeric = Number(limitValue.value)
  if (!Number.isFinite(numeric) || numeric <= 0) {
    draftError.value = '返回条数上限必须为正整数'
    return
  }
  cloned.limit = Math.min(1000, Math.trunc(numeric))
  submitRerun(cloned)
}

function formatJson(value: unknown): string {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

async function copyText(text: string | null | undefined, label: string): Promise<void> {
  if (!text) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(String(text))
    } else {
      const area = document.createElement('textarea')
      area.value = String(text)
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      document.body.removeChild(area)
    }
    showToast(`${label} 已复制到剪贴板`)
  } catch {
    showToast('复制失败，请手动选择复制', 'error')
  }
}
</script>

<template>
  <div class="border-b border-slate-200 bg-slate-50/70">
    <button
      type="button"
      class="flex w-full items-center justify-between gap-2 px-4 py-2 text-left text-xs text-slate-500 transition hover:bg-slate-100/70"
      @click="isExpanded = !isExpanded"
    >
      <span class="flex min-w-0 items-center gap-1.5">
        <ClipboardCheck class="h-3.5 w-3.5 shrink-0 text-blue-600" />
        <span class="truncate">
          <span class="font-medium text-slate-600">取数口径：</span>{{ caliberSummary }}
        </span>
      </span>
      <span class="inline-flex shrink-0 items-center gap-1 text-[11px] text-slate-400">
        {{ isExpanded ? '收起说明书' : '展开说明书与条件微调' }}
        <ChevronDown
          class="h-3.5 w-3.5 transition-transform"
          :class="isExpanded ? 'rotate-180' : ''"
        />
      </span>
    </button>
    <div v-if="isExpanded" class="border-t border-slate-200 bg-white px-4 py-3.5">
    <div class="flex flex-wrap items-center gap-2">
      <span class="inline-flex items-center gap-1.5 text-sm font-semibold text-slate-900">
        <ClipboardCheck class="h-4 w-4 text-blue-600" />
        取数说明书
      </span>
      <span
        v-if="props.card?.domain_name"
        class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[11px] font-semibold text-violet-700"
      >
        业务域 · {{ props.card.domain_name }}
      </span>
      <span
        v-if="props.cacheHit"
        class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700"
      >
        缓存命中
      </span>
      <span class="ml-auto inline-flex items-center gap-2 text-[11px] text-slate-500">
        <Clock3 v-if="props.durationMs !== null && props.durationMs !== undefined" class="h-3.5 w-3.5" />
        <span v-if="props.durationMs !== null && props.durationMs !== undefined" class="font-mono tabular-nums">
          {{ props.durationMs }} ms
        </span>
        <span v-if="props.traceId" class="font-mono text-slate-400">
          trace {{ props.traceId.slice(0, 8) }}
        </span>
      </span>
    </div>

    <!-- 三段式人话说明书 -->
    <div class="mt-3 grid grid-cols-1 gap-2.5 lg:grid-cols-3">
      <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
        <div class="mb-1.5 flex items-center gap-1.5 text-xs font-semibold text-slate-700">
          <Database class="h-3.5 w-3.5 text-blue-600" />
          数据来源与时效
        </div>
        <div class="space-y-1.5 text-xs leading-relaxed text-slate-600">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="text-slate-400">数据源</span>
            <span class="font-medium text-slate-800">
              {{ props.card?.datasource_name || props.card?.datasource_id || '默认数据仓库' }}
            </span>
            <span
              class="inline-flex rounded border px-1 py-0.5 font-mono text-[10px] font-semibold"
              :class="dialectBadgeClass"
            >
              {{ dialectCode }}
            </span>
          </div>
          <div>
            <span class="text-slate-400">截至日期</span>
            <span class="ml-1 font-medium text-slate-800">
              {{ props.card?.effective_date || '未限定' }}
            </span>
          </div>
          <div>
            <span class="text-slate-400">来源对象</span>
            <span class="ml-1 font-medium text-slate-800">{{ formatSources(props.card) }}</span>
          </div>
        </div>
      </div>

      <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
        <div class="mb-1.5 flex items-center gap-1.5 text-xs font-semibold text-slate-700">
          <Calculator class="h-3.5 w-3.5 text-blue-600" />
          计算与防错说明
        </div>
        <div class="flex flex-wrap items-center gap-1.5">
          <span
            class="rounded-full border px-2 py-0.5 text-[11px] font-medium"
            :class="
              props.card?.is_downgraded
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-indigo-200 bg-indigo-50 text-indigo-700'
            "
          >
            {{ props.card?.is_downgraded ? '单表最小覆盖 · 0 JOIN' : '跨表安全关联' }}
          </span>
          <span
            v-if="props.card?.fanout_protected"
            class="rounded-full border border-orange-200 bg-orange-50 px-2 py-0.5 text-[11px] font-medium text-orange-700"
          >
            N:M 防膨胀预聚合
          </span>
          <span
            v-if="semiAdditiveNotes.length"
            class="rounded-full border border-teal-200 bg-teal-50 px-2 py-0.5 text-[11px] font-medium text-teal-700"
          >
            半可加时点保护
          </span>
        </div>
        <div class="mt-1.5 space-y-1 text-xs leading-relaxed text-slate-600">
          <p v-if="props.card?.fanout_protected">
            已检测到多事实对象 / N:M 关联，先按局部键预聚合再 JOIN，避免重复计数膨胀。
            <span v-if="props.card.pre_agg_objects?.length" class="text-slate-500">
              （预聚合：{{ props.card.pre_agg_objects.join('、') }}）
            </span>
          </p>
          <p v-if="semiAdditiveNotes.length">
            时点半可加指标已按最新时点值保护：{{ semiAdditiveNotes.join('；') }}
          </p>
          <div v-if="formulaHints.length" class="flex flex-wrap gap-1.5">
            <span
              v-for="item in formulaHints"
              :key="item.poolId"
              class="rounded-md border border-violet-200 bg-violet-50 px-1.5 py-0.5 text-[11px] text-violet-700"
              :title="item.formula"
            >
              衍生公式 · {{ item.name }} = {{ item.formula }}
            </span>
          </div>
          <p v-if="props.card?.downgrade_reason" class="text-emerald-700">
            {{ props.card.downgrade_reason }}
          </p>
          <p
            v-if="
              !props.card?.fanout_protected &&
              !semiAdditiveNotes.length &&
              !formulaHints.length &&
              !props.card?.downgrade_reason
            "
            class="text-slate-500"
          >
            当前查询未触发衍生公式或防膨胀分支，按确定性口径直接聚合。
          </p>
        </div>
      </div>

      <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
        <div class="mb-1.5 flex items-center gap-1.5 text-xs font-semibold text-slate-700">
          <ShieldCheck class="h-3.5 w-3.5 text-blue-600" />
          安全与权限范围
        </div>
        <div class="space-y-1.5 text-xs leading-relaxed text-slate-600">
          <div>
            <span class="text-slate-400">行级权限</span>
            <div class="mt-0.5 break-all font-medium text-slate-800">
              {{ masterPermissionText }}
            </div>
          </div>
          <div>
            <span class="text-slate-400">脱敏列</span>
            <div class="mt-0.5 flex flex-wrap gap-1">
              <template v-if="props.maskedColumns.length">
                <span
                  v-for="column in props.maskedColumns"
                  :key="column"
                  class="rounded-md border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[11px] text-amber-700"
                >
                  {{ column }}
                </span>
              </template>
              <span v-else class="text-slate-500">无敏感列需脱敏</span>
            </div>
          </div>
          <div v-if="props.card?.grounding_notes?.length" class="flex flex-wrap items-center gap-1">
            <span class="text-slate-400">实体值对齐</span>
            <span
              v-for="(note, idx) in props.card.grounding_notes"
              :key="idx"
              class="rounded-md border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 text-[11px] text-emerald-700"
            >
              {{ note }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- Phase 10B：生效的业务口径与规则 -->
    <div
      v-if="triggeredRules.length"
      class="mt-2.5 rounded-xl border border-amber-200 bg-amber-50/40 px-3 py-2.5"
    >
      <div class="flex flex-wrap items-center gap-1.5 text-xs font-semibold text-amber-900">
        <span class="h-1.5 w-1.5 rounded-full bg-amber-500" />
        生效的业务口径与规则
        <span class="text-[11px] font-normal text-amber-600">
          共 {{ triggeredRules.length }} 条业务口径已自动套用
        </span>
      </div>
      <div class="mt-1.5 flex flex-wrap gap-1.5">
        <span
          v-for="(rule, idx) in triggeredRules"
          :key="`triggered-rule-${rule.rule_id || idx}`"
          class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium"
          :class="ruleBadgeClass(rule)"
          :title="rule.rule_prompt_text || rule.rule_name || ''"
        >
          {{ ruleTypeLabel(rule) }}：{{ rule.rule_name || rule.rule_id || '未命名规则' }}
        </span>
      </div>
      <ul v-if="triggeredRules.some((rule) => rule.rule_prompt_text)" class="mt-1.5 space-y-1">
        <li
          v-for="(rule, idx) in triggeredRules.filter((item) => item.rule_prompt_text)"
          :key="`triggered-rule-text-${rule.rule_id || idx}`"
          class="text-[11px] leading-relaxed text-amber-800/80"
        >
          <span class="font-medium">{{ rule.rule_name || rule.rule_id }}：</span>{{ rule.rule_prompt_text }}
        </li>
      </ul>
    </div>

    <!-- Phase 7B：实体关联路径白盒 -->
    <div
      v-if="entityPaths.length"
      class="mt-2.5 rounded-xl border border-sky-200 bg-sky-50/50 px-3 py-2.5"
    >
      <div class="flex items-center gap-1.5 text-xs font-semibold text-sky-800">
        <span class="h-1.5 w-1.5 rounded-full bg-sky-500" />
        实体关联路径
        <span class="text-[11px] font-normal text-sky-500">
          实体关系图白名单最小连通路径
        </span>
      </div>
      <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-700">
        <template v-for="(path, idx) in entityPaths" :key="`entity-path-${idx}`">
          <span
            v-if="idx === 0 || entityPaths[idx - 1].target_entity !== path.source_entity"
            class="rounded-full border border-sky-200 bg-white px-2 py-0.5 font-medium text-sky-800"
          >
            {{ path.source_entity }}
          </span>
          <span class="rounded-full bg-sky-100 px-1.5 py-0.5 font-mono text-[10px] text-sky-700">
            —[{{ path.relation_label }}]→
          </span>
          <span
            class="rounded-full border border-sky-200 bg-white px-2 py-0.5 font-medium text-sky-800"
          >
            {{ path.target_entity }}
          </span>
          <span v-if="path.cardinality" class="text-[10px] text-slate-400">
            {{ path.cardinality }}
          </span>
        </template>
      </div>
    </div>

    <!-- Phase 7B：标准字典归一化与主数据主体锚定标签 -->
    <div v-if="hasValueGrounding" class="mt-2.5 flex flex-wrap items-center gap-1.5">
      <span
        v-for="(match, idx) in dictMatches"
        :key="`dict-match-${idx}`"
        class="inline-flex items-center rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
      >
        枚举识别：「{{ match.matched_text }}」→
        {{ match.display_label || match.logical_code }}<span v-if="match.logical_code"> ({{ match.logical_code }})</span>
      </span>
      <span
        v-for="(match, idx) in masterMatches"
        :key="`master-match-${idx}`"
        class="inline-flex items-center rounded-full border border-sky-200 bg-sky-50 px-2 py-0.5 text-[11px] font-medium text-sky-700"
      >
        主体识别：「{{ match.matched_text }}」→
        {{ masterRoleText(match) }}：{{ match.canonical_value }}<span v-if="match.trigger_keyword">（触发词：{{ match.trigger_keyword }}）</span>
      </span>
    </div>

    <!-- Phase 5B：跨表关联解释（后端自动拼装 join_explanations） -->
    <div
      v-if="joinExplanations.length"
      class="mt-2.5 rounded-xl border border-violet-200 bg-violet-50/40 px-3 py-2.5"
    >
      <div class="flex items-center gap-1.5 text-xs font-semibold text-violet-800">
        <span class="h-1.5 w-1.5 rounded-full bg-violet-500" />
        跨表关联解释
        <span class="text-[11px] font-normal text-violet-500">
          共 {{ joinExplanations.length }} 条业务人话说明
        </span>
      </div>
      <ul class="mt-1.5 space-y-1.5">
        <li
          v-for="(item, idx) in joinExplanations"
          :key="idx"
          class="flex items-start gap-2 text-xs leading-relaxed text-slate-700"
        >
          <span
            class="mt-0.5 shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
            :class="
              item.anti_fanout_enabled
                ? 'border-violet-300 bg-white text-violet-700'
                : 'border-slate-200 bg-white text-slate-600'
            "
          >
            {{ item.cardinality }}
          </span>
          <span>{{ item.human_text }}</span>
        </li>
      </ul>
    </div>

    <!-- 跨表水位线对齐提示 -->
    <div
      v-if="waterlineNotes.length"
      class="mt-2.5 flex items-start gap-2 rounded-xl border border-sky-200 bg-sky-50 px-3 py-2 text-xs leading-relaxed text-sky-800"
    >
      <span class="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-sky-500" />
      <div>
        <span class="font-semibold">跨表公共水位线对齐：</span>
        {{ waterlineNotes.join('；') }}
      </div>
    </div>
    <div v-if="otherNotes.length" class="mt-2 text-xs leading-relaxed text-slate-500">
      口径说明：{{ otherNotes.join('；') }}
    </div>

    <!-- 可点击微调的口径胶囊 -->
    <div v-if="canEditAny" class="relative mt-3">
      <div class="flex flex-wrap items-center gap-1.5">
        <span class="text-xs font-medium text-slate-500">口径胶囊 · 点击微调并重查</span>
        <button
          v-if="canEditTime"
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 px-2.5 py-1 text-[11px] font-medium text-blue-700 transition hover:border-blue-300 hover:bg-blue-100 disabled:opacity-50"
          :disabled="props.rerunning"
          @click="openEditor('time')"
        >
          {{ timeChipLabel }}
          <Pencil class="h-3 w-3" />
        </button>
        <button
          v-for="chip in filterChips"
          :key="`chip-${chip.index}-${chip.poolId}`"
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-2.5 py-1 text-[11px] text-slate-700 transition hover:border-blue-300 hover:text-blue-700 disabled:opacity-50"
          :disabled="props.rerunning"
          @click="openEditor(chip.index)"
        >
          {{ chip.display }}
          <Pencil class="h-3 w-3 text-slate-400" />
        </button>
        <button
          v-if="canEditLimit && limitChipLabel"
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-2.5 py-1 text-[11px] text-slate-700 transition hover:border-blue-300 hover:text-blue-700 disabled:opacity-50"
          :disabled="props.rerunning"
          @click="openEditor('limit')"
        >
          {{ limitChipLabel }}
          <Pencil class="h-3 w-3 text-slate-400" />
        </button>
      </div>

      <!-- 轻量 Popover：修改后直接免 LLM 重查 -->
      <Transition name="capsule-fade">
        <div
          v-if="editTarget !== null"
          class="absolute left-0 top-full z-30 mt-2 w-80 max-w-[92vw] rounded-2xl border border-slate-200 bg-white p-3 text-xs shadow-xl"
        >
          <!-- 时间胶囊 -->
          <template v-if="editTarget === 'time'">
            <div class="mb-2 flex items-center justify-between">
              <span class="font-semibold text-slate-800">微调时间口径</span>
              <button
                v-if="timeRange && timeRangeType !== 'LATEST'"
                type="button"
                class="text-[11px] text-blue-600 hover:text-blue-700"
                @click="restoreLatestTime"
              >
                恢复最新交易日
              </button>
            </div>
            <div v-if="timeRangeType === 'RELATIVE'" class="flex items-center gap-2">
              <label class="text-[11px] text-slate-500">相对值</label>
              <input
                v-model="relativeValue"
                type="number"
                min="1"
                class="h-8 w-24 rounded-lg border border-slate-300 px-2.5 text-xs focus:border-blue-400 focus:outline-none"
              />
              <span class="text-[11px] text-slate-400">{{ String(timeRange?.relative_unit || '') }}</span>
            </div>
            <div v-else class="flex flex-wrap items-center gap-2">
              <label class="text-[11px] text-slate-500">开始</label>
              <input
                v-model="timeStart"
                type="date"
                class="h-8 rounded-lg border border-slate-300 px-2 text-xs focus:border-blue-400 focus:outline-none"
              />
              <label class="text-[11px] text-slate-500">结束</label>
              <input
                v-model="timeEnd"
                type="date"
                class="h-8 rounded-lg border border-slate-300 px-2 text-xs focus:border-blue-400 focus:outline-none"
              />
            </div>
            <p class="mt-1.5 text-[11px] text-slate-400">修改后按指定时间范围直接重查（免 LLM）</p>
          </template>

          <!-- 筛选条件胶囊 -->
          <template v-else-if="typeof editTarget === 'number'">
            <div class="mb-2 font-semibold text-slate-800">
              微调筛选条件 · {{ filterChips[editTarget]?.label || '筛选条件' }}
            </div>
            <input
              v-model="editValues[editTarget]"
              class="h-8 w-full rounded-lg border border-slate-300 px-2.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none focus:ring-2 focus:ring-blue-100"
              placeholder="多个值用逗号分隔"
            />
            <p class="mt-1.5 text-[11px] text-slate-400">修改后按新条件直接重查（免 LLM）</p>
          </template>

          <!-- TopN 胶囊 -->
          <template v-else-if="editTarget === 'limit'">
            <div class="mb-2 font-semibold text-slate-800">微调返回条数上限</div>
            <div class="flex items-center gap-2">
              <input
                v-model="limitValue"
                type="number"
                min="1"
                max="1000"
                class="h-8 w-28 rounded-lg border border-slate-300 px-2.5 text-xs focus:border-blue-400 focus:outline-none"
              />
              <span class="text-[11px] text-slate-400">行（1 ~ 1000）</span>
            </div>
          </template>

          <div
            v-if="draftError"
            class="mt-2 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] text-rose-700"
          >
            {{ draftError }}
          </div>
          <div class="mt-2.5 flex justify-end gap-2">
            <button
              type="button"
              class="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-[11px] text-slate-600 hover:bg-slate-50"
              @click="editTarget = null"
            >
              取消
            </button>
            <button
              type="button"
              :disabled="props.rerunning"
              class="inline-flex items-center gap-1 rounded-lg bg-blue-600 px-3 py-1.5 text-[11px] font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
              @click="
                editTarget === 'time'
                  ? applyTimeEdit()
                  : editTarget === 'limit'
                    ? applyLimitEdit()
                    : typeof editTarget === 'number'
                      ? applyFilterEdit(editTarget)
                      : undefined
              "
            >
              {{ props.rerunning ? '重查中…' : '应用并重查（免 LLM）' }}
            </button>
          </div>
        </div>
      </Transition>
    </div>

    <!-- 折叠展开：专家技术白盒 -->
    <div class="mt-3 border-t border-slate-100 pt-3">
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 text-xs font-medium text-slate-600 transition hover:text-blue-700"
        @click="expertOpen = !expertOpen"
      >
        <span class="inline-flex items-center gap-1.5">
          <Code2 class="h-3.5 w-3.5 text-slate-400" />
          专家技术白盒 · SQL / JSON DSL / 各阶段耗时分布
        </span>
        <ChevronDown
          class="h-3.5 w-3.5 text-slate-400 transition-transform"
          :class="expertOpen ? 'rotate-180' : ''"
        />
      </button>

      <div v-if="expertOpen" class="mt-2.5 space-y-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="inline-flex rounded-lg bg-slate-100 p-0.5 text-[11px]">
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium transition"
              :class="
                expertTab === 'classic'
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-800'
              "
              @click="expertTab = 'classic'"
            >
              SQL / JSON DSL
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium transition"
              :class="
                expertTab === 'evolution'
                  ? 'bg-white text-blue-700 shadow-sm'
                  : 'text-slate-500 hover:text-slate-800'
              "
              @click="expertTab = 'evolution'"
            >
              SQL 演化链路
              <span
                v-if="s2sqlEvolutionActive"
                class="rounded-full border border-indigo-200 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700"
              >
                {{ props.engineMode }}
              </span>
            </button>
          </div>
          <div v-if="s2sqlEvolutionActive" class="flex flex-wrap items-center gap-1.5">
            <span
              class="rounded-full border border-indigo-200 bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700"
            >
              OnePassSC 共识度 · {{ consensusVotesText || '—' }}
            </span>
            <span
              v-if="consensusPercentText"
              class="rounded-full border border-slate-200 bg-white px-2 py-0.5 font-mono text-[10px] text-slate-500"
            >
              {{ consensusPercentText }}
            </span>
            <span
              class="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[10px] text-slate-500"
            >
              引擎 {{ props.engineMode || 'DSL' }} · 投票 {{ props.scVotes || 1 }}x
            </span>
          </div>
        </div>

        <div
          class="flex flex-wrap items-center gap-2 rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2"
        >
          <span class="text-[11px] font-semibold text-slate-500">关联优化策略</span>
          <span
            class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-semibold"
            :class="joinStrategyBadgeClass"
          >
            {{ joinStrategyLabel }}
          </span>
          <span class="text-[11px] leading-relaxed text-slate-500">
            {{ joinStrategyReason }}
          </span>
        </div>

        <div
          v-if="props.executionSteps.length"
          class="rounded-xl border border-slate-200 bg-slate-50/70 p-3"
        >
          <div class="mb-2 text-[11px] font-semibold text-slate-500">各阶段耗时分布</div>
          <div class="space-y-1.5">
            <div
              v-for="step in props.executionSteps"
              :key="step.step_key"
              class="flex items-center gap-2 text-[11px]"
            >
              <span class="w-32 shrink-0 truncate text-slate-600">{{ step.title }}</span>
              <div class="h-1.5 flex-1 overflow-hidden rounded-full bg-slate-200">
                <div class="h-full rounded-full bg-blue-500" :style="{ width: stepBarWidth(step) }" />
              </div>
              <span class="w-16 shrink-0 text-right font-mono tabular-nums text-slate-500">
                {{ (Math.max(0, Number(step.latency_ms) || 0) / 1000).toFixed(2) }}s
              </span>
            </div>
          </div>
        </div>

        <div v-if="expertTab === 'classic'" class="grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div class="min-w-0">
            <div class="mb-1.5 flex items-center justify-between gap-2">
              <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                Compiled SQL
              </span>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-blue-700"
                @click="copyText(props.debugSql, 'SQL')"
              >
                <Copy class="h-3 w-3" />
                复制
              </button>
            </div>
            <pre
              class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100"
            >{{ props.debugSql || '暂无 SQL' }}</pre>
          </div>
          <div class="min-w-0">
            <div class="mb-1.5 flex items-center justify-between gap-2">
              <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                JSON DSL
              </span>
              <button
                type="button"
                class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-blue-700"
                @click="copyText(formatJson(props.dsl), 'JSON DSL')"
              >
                <Copy class="h-3 w-3" />
                复制
              </button>
            </div>
            <pre
              class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-emerald-200"
            >{{ formatJson(props.dsl) || '暂无 DSL' }}</pre>
          </div>
        </div>

        <div v-else class="space-y-2.5">
          <div
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-100 bg-indigo-50/60 px-3 py-2 text-[11px] text-indigo-800"
          >
            <span class="font-semibold">SQL 演化链路</span>
            <span class="font-mono text-[10px] text-slate-500">
              1. 原始 S2SQL → 2. 规则修正 S2SQL → 3. 最终物理执行 SQL（含内层本体 CTE）
            </span>
          </div>
          <div class="grid grid-cols-1 gap-3 xl:grid-cols-3">
            <div class="min-w-0">
              <div class="mb-1.5 flex items-center justify-between gap-2">
                <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  1. 原始 S2SQL
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-blue-700"
                  @click="copyText(props.parsedS2sql, '原始 S2SQL')"
                >
                  <Copy class="h-3 w-3" />
                  复制
                </button>
              </div>
              <pre
                class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-sky-100"
              >{{ props.parsedS2sql || '当前未产出原始 S2SQL（默认 DSL 路由或解析失败）' }}</pre>
            </div>
            <div class="min-w-0">
              <div class="mb-1.5 flex items-center justify-between gap-2">
                <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  2. 规则修正 S2SQL
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-blue-700"
                  @click="copyText(props.correctedS2sql, '规则修正 S2SQL')"
                >
                  <Copy class="h-3 w-3" />
                  复制
                </button>
              </div>
              <div class="mb-1.5 flex flex-wrap items-center gap-1">
                <span
                  v-if="props.ruleCorrections.length"
                  class="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700"
                >
                  rule_corrections · {{ props.ruleCorrections.length }}
                </span>
                <span
                  v-for="(correction, idx) in props.ruleCorrections"
                  :key="idx"
                  class="rounded-md border border-amber-200 bg-amber-50/70 px-1.5 py-0.5 text-[10px] text-amber-700"
                >
                  {{ correction }}
                </span>
                <span v-if="!props.ruleCorrections.length" class="text-[10px] text-slate-400">
                  无需规则修正
                </span>
              </div>
              <pre
                class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-amber-100"
              >{{ props.correctedS2sql || '当前未产出规则修正 S2SQL' }}</pre>
            </div>
            <div class="min-w-0">
              <div class="mb-1.5 flex items-center justify-between gap-2">
                <span class="text-[11px] font-semibold uppercase tracking-wider text-slate-500">
                  3. 最终物理执行 SQL（含内层本体 CTE）
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-blue-700"
                  @click="copyText(props.debugSql, '最终物理 SQL')"
                >
                  <Copy class="h-3 w-3" />
                  复制
                </button>
              </div>
              <pre
                class="custom-scrollbar max-h-72 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100"
              >{{ props.debugSql || '暂无物理执行 SQL' }}</pre>
            </div>
          </div>
        </div>
      </div>
    </div>
    </div>
  </div>
</template>

<style scoped>
.capsule-fade-enter-active,
.capsule-fade-leave-active {
  transition: opacity 0.12s ease, transform 0.12s ease;
}
.capsule-fade-enter-from,
.capsule-fade-leave-to {
  opacity: 0;
  transform: translateY(4px);
}
</style>
