<script setup lang="ts">
import { computed } from 'vue'
import { RotateCcw, Wrench } from 'lucide-vue-next'
import type {
  ZeroResultDiagnosis,
  ZeroResultSuggestedAction,
} from '@/api/queryStream'

const props = withDefaults(
  defineProps<{
    diagnosis: ZeroResultDiagnosis | null
    dsl?: Record<string, unknown> | null
    loading?: boolean
  }>(),
  {
    dsl: null,
    loading: false,
  },
)

const emit = defineEmits<{
  (
    event: 'apply',
    value: { dsl: Record<string, unknown>; reason: 'ZERO_RESULT_FIX' },
  ): void
}>()

interface RescueAction extends ZeroResultSuggestedAction {
  patched_dsl: Record<string, unknown>
  label: string
  action: string
}

const reasons = computed(() => props.diagnosis?.reasons || [])

const backendActions = computed<RescueAction[]>(() =>
  (props.diagnosis?.suggested_actions || [])
    .filter(
      (item): item is ZeroResultSuggestedAction & { patched_dsl: Record<string, unknown> } =>
        !!item && !!item.patched_dsl,
    )
    .map((item) => ({
      ...item,
      patched_dsl: item.patched_dsl,
      label: String(item.label || item.action || '一键按建议重查'),
      action: String(item.action || 'APPLY_PATCH'),
    })),
)

function cloneDsl(): Record<string, unknown> | null {
  if (!props.dsl) return null
  try {
    return JSON.parse(JSON.stringify(props.dsl)) as Record<string, unknown>
  } catch {
    return null
  }
}

const rescueActions = computed<RescueAction[]>(() => {
  const base = cloneDsl()
  if (!base) return []
  const list: RescueAction[] = []
  const timeRange =
    base.time_range && typeof base.time_range === 'object'
      ? (base.time_range as Record<string, unknown>)
      : null
  const already30d =
    !!timeRange &&
    String(timeRange.type || '').toUpperCase() === 'RELATIVE' &&
    String(timeRange.relative_unit || '').toUpperCase() === 'DAY' &&
    Number(timeRange.relative_value) === 30
  if (!already30d) {
    const relaxed = cloneDsl()
    if (relaxed) {
      const poolId =
        (timeRange && typeof timeRange.time_pool_id === 'string' && timeRange.time_pool_id) ||
        'pool_trade_date'
      relaxed.time_range = {
        time_pool_id: poolId,
        type: 'RELATIVE',
        relative_unit: 'DAY',
        relative_value: 30,
        start_date: null,
        end_date: null,
      }
      list.push({
        action: 'RELAX_TIME_30D',
        label: '放宽时间范围至近 30 天重查',
        description: '将时间条件放宽为近 30 个自然日，排查因单日无数据导致的空结果',
        patched_dsl: relaxed,
      })
    }
  }
  const filters =
    base.filters && typeof base.filters === 'object'
      ? (base.filters as { conditions?: unknown[] })
      : null
  const conditions = Array.isArray(filters?.conditions) ? filters.conditions : []
  const backendHasRemove = backendActions.value.some((item) => item.action === 'REMOVE_FILTER')
  if (conditions.length > 0 && (!backendHasRemove || conditions.length > 1)) {
    const cleaned = cloneDsl()
    if (cleaned) {
      const nextFilters =
        cleaned.filters && typeof cleaned.filters === 'object'
          ? (cleaned.filters as Record<string, unknown>)
          : { logic: 'AND', conditions: [] }
      nextFilters.conditions = []
      cleaned.filters = nextFilters
      list.push({
        action: 'REMOVE_CURRENT_FILTERS',
        label: '移除当前筛选条件重查',
        description: '清空当前全部筛选条件，仅保留 RLS 数据权限重新查询',
        patched_dsl: cleaned,
      })
    }
  }
  return list
})

const allActions = computed<RescueAction[]>(() => {
  const merged: RescueAction[] = []
  for (const action of [...rescueActions.value, ...backendActions.value]) {
    const key = `${action.action}|${action.label}`
    if (merged.some((item) => `${item.action}|${item.label}` === key)) continue
    merged.push(action)
  }
  return merged
})

const primaryAction = computed(() => allActions.value[0] || null)
const secondaryActions = computed(() => allActions.value.slice(1))

function reasonText(reason: Record<string, unknown>): string {
  if (typeof reason.message === 'string' && reason.message) return reason.message
  try {
    return JSON.stringify(reason)
  } catch {
    return String(reason)
  }
}

function reasonBadge(reason: Record<string, unknown>): string {
  const type = typeof reason.type === 'string' ? reason.type : ''
  if (type === 'NON_TRADING_DAY') return '非交易日'
  if (type === 'ENTITY_NOT_ALIGNED') return '实体未对齐'
  if (type === 'OVER_STRICT_FILTER') return '筛选过严'
  if (type === 'NO_DATA') return '暂无数据'
  return type || '归因'
}

function applyAction(action: RescueAction): void {
  if (props.loading) return
  emit('apply', { dsl: action.patched_dsl, reason: 'ZERO_RESULT_FIX' })
}

function applyPrimary(): void {
  if (!primaryAction.value) return
  applyAction(primaryAction.value)
}
</script>

<template>
  <div class="border-t border-amber-200 bg-amber-50/80 px-4 py-3.5">
    <div class="flex flex-wrap items-start justify-between gap-2">
      <div class="flex items-start gap-2">
        <span
          class="mt-0.5 inline-flex h-5 w-5 items-center justify-center rounded-full bg-amber-100 text-[11px] font-bold text-amber-700"
        >
          !
        </span>
        <div>
          <div class="text-sm font-semibold text-amber-900">查询返回 0 行 · 自动归因急救</div>
          <div class="mt-0.5 text-xs text-amber-700">
            已启用强制 RLS 的探测查询定位原因，可一键放宽条件或去筛选后重新取数。
          </div>
        </div>
      </div>
      <button
        v-if="primaryAction"
        :disabled="loading"
        class="inline-flex items-center gap-1.5 rounded-xl bg-amber-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-amber-700 disabled:cursor-not-allowed disabled:opacity-50"
        @click="applyPrimary"
      >
        <RotateCcw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        {{ loading ? '重查中…' : primaryAction.label }}
      </button>
    </div>

    <ul v-if="reasons.length" class="mt-3 space-y-1.5">
      <li
        v-for="(reason, idx) in reasons"
        :key="idx"
        class="flex items-start gap-2 rounded-lg border border-amber-200 bg-white/80 px-2.5 py-1.5 text-xs text-amber-900"
      >
        <span
          class="shrink-0 rounded-full border border-amber-300 bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800"
        >
          {{ reasonBadge(reason) }}
        </span>
        <span class="leading-relaxed">{{ reasonText(reason) }}</span>
      </li>
    </ul>
    <div v-else class="mt-2 text-xs text-amber-700">未命中可自动修复的归因，请调整问题或条件。</div>

    <div v-if="secondaryActions.length" class="mt-2.5 flex flex-wrap items-center gap-2">
      <span class="inline-flex items-center gap-1 text-[11px] text-amber-700">
        <Wrench class="h-3 w-3" />
        急救按钮
      </span>
      <button
        v-for="(action, idx) in secondaryActions"
        :key="`${action.action}-${idx}`"
        :disabled="loading"
        class="rounded-lg border border-amber-300 bg-white px-2.5 py-1.5 text-[11px] font-medium text-amber-800 transition hover:bg-amber-100 disabled:opacity-50"
        :title="action.description || action.label"
        @click="applyAction(action)"
      >
        {{ action.label }}
      </button>
    </div>
  </div>
</template>
