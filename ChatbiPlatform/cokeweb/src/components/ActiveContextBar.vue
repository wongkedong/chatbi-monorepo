<script setup lang="ts">
import { computed } from 'vue'
import { RotateCcw, X } from 'lucide-vue-next'

interface DslCondition {
  pool_id?: string
  op?: string
  value?: unknown[]
  [key: string]: unknown
}

const props = withDefaults(
  defineProps<{
    visible: boolean
    turnIndex?: number | null
    dsl?: Record<string, unknown> | null
    busy?: boolean
  }>(),
  {
    turnIndex: null,
    dsl: null,
    busy: false,
  },
)

const emit = defineEmits<{
  (e: 'reset'): void
  (e: 'remove-condition', index: number): void
}>()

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

function poolLabel(poolId?: string): string {
  const key = String(poolId || '')
  return POOL_LABELS[key] || key.replace(/^pool_/, '') || '条件'
}

function formatCondition(condition: DslCondition): string {
  const label = poolLabel(condition.pool_id)
  const op = String(condition.op || 'EQ')
  const values = Array.isArray(condition.value) ? condition.value : []
  const valueText =
    op === 'IS_NULL'
      ? ''
      : values.length
        ? values.map((item) => String(item)).join(' / ')
        : ''
  if (!valueText) return `${label} ${OP_LABELS[op] || op}`
  return `${label} ${OP_LABELS[op] || '='} ${valueText}`
}

const conditions = computed<DslCondition[]>(() => {
  const filters = props.dsl?.filters
  if (!filters || typeof filters !== 'object') return []
  const list = (filters as { conditions?: unknown }).conditions
  if (!Array.isArray(list)) return []
  return list.filter(
    (item): item is DslCondition => Boolean(item) && typeof item === 'object',
  )
})

const limitChip = computed<string>(() => {
  const raw = Number(props.dsl?.limit)
  if (!Number.isFinite(raw) || raw <= 0) return ''
  if (raw > 100) return ''
  return `Top ${raw}`
})

const timeChip = computed<string>(() => {
  const timeRange = props.dsl?.time_range
  if (!timeRange || typeof timeRange !== 'object') return ''
  const type = String((timeRange as { type?: unknown }).type || '').toUpperCase()
  if (type === 'LATEST') return '最新交易日'
  if (type === 'YTD') return '今年以来'
  if (type === 'RELATIVE') {
    const numeric = Number((timeRange as { relative_value?: unknown }).relative_value)
    const unit = String((timeRange as { relative_unit?: unknown }).relative_unit || '')
    if (Number.isFinite(numeric) && numeric > 0) {
      const unitLabel =
        unit === 'TRADING_DAY' ? '交易日' : unit === 'MONTH' ? '个月' : '天'
      return `近 ${numeric} ${unitLabel}`
    }
  }
  return ''
})
</script>

<template>
  <div
    v-if="visible"
    class="flex flex-wrap items-center gap-1.5 rounded-xl border border-blue-100 bg-blue-50/60 px-3 py-2 text-xs text-slate-600"
  >
    <span class="inline-flex items-center gap-1 font-medium text-blue-700">
      <span class="h-1.5 w-1.5 rounded-full bg-blue-600" />
      延续第 {{ turnIndex ?? 1 }} 轮
    </span>

    <span
      v-if="timeChip"
      class="rounded-full border border-white bg-white/80 px-2 py-0.5 text-[11px] text-slate-600 shadow-sm"
    >
      {{ timeChip }}
    </span>

    <span
      v-for="(condition, index) in conditions"
      :key="`${condition.pool_id || 'cond'}-${index}`"
      class="inline-flex items-center gap-1 rounded-full border border-white bg-white/80 px-2 py-0.5 text-[11px] text-slate-700 shadow-sm"
    >
      {{ formatCondition(condition) }}
      <button
        type="button"
        class="rounded-full p-0.5 text-slate-400 transition hover:bg-rose-50 hover:text-rose-600 disabled:cursor-not-allowed disabled:opacity-40"
        :disabled="busy"
        title="剔除该筛选条件"
        aria-label="剔除该筛选条件"
        @click="emit('remove-condition', index)"
      >
        <X class="h-3 w-3" />
      </button>
    </span>

    <span
      v-if="limitChip"
      class="rounded-full border border-white bg-white/80 px-2 py-0.5 text-[11px] text-slate-600 shadow-sm"
    >
      {{ limitChip }}
    </span>

    <span v-if="!conditions.length && !limitChip && !timeChip" class="text-[11px] text-slate-400">
      当前无附加筛选条件
    </span>

    <button
      type="button"
      class="ml-auto inline-flex items-center gap-1 rounded-lg border border-blue-100 bg-white/80 px-2 py-1 text-[11px] font-medium text-slate-500 transition hover:border-amber-200 hover:bg-amber-50 hover:text-amber-700 disabled:cursor-not-allowed disabled:opacity-50"
      :disabled="busy"
      title="一键重置当前上下文"
      @click="emit('reset')"
    >
      <RotateCcw class="h-3 w-3" />
      重置上下文
    </button>
  </div>
</template>
