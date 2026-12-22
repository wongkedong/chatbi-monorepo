<script setup lang="ts">
import { computed } from 'vue'
import type { StreamMaintenanceDegradedPayload } from '@/api/queryStream'

const props = defineProps<{
  payload: StreamMaintenanceDegradedPayload
}>()

const pools = computed(() => props.payload.degraded_pools || [])
const poolNames = computed(() =>
  Array.from(
    new Set(
      pools.value
        .map((pool) => String(pool.pool_name || pool.pool_id || '').trim())
        .filter(Boolean),
    ),
  ),
)

function tagText(pool: Record<string, unknown>): string {
  const kind = String(pool.pool_kind || '').toUpperCase()
  if (kind === 'FORMULA') return '衍生公式池'
  return '基础语义字段'
}
</script>

<template>
  <div class="overflow-hidden rounded-2xl border border-amber-300 bg-gradient-to-br from-amber-50 via-white to-amber-50 shadow-sm">
    <div class="flex items-start gap-3 border-b border-amber-200 px-4 py-3.5">
      <div
        class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-amber-100 text-amber-700"
      >
        <svg class="h-5 w-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            d="M12 9v4m0 4h.01M10.3 3.9L1.8 18a2 2 0 001.7 3h17a2 2 0 001.7-3L13.7 3.9a2 2 0 00-3.4 0z"
          />
        </svg>
      </div>
      <div class="min-w-0 flex-1">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-sm font-semibold text-amber-900">指标维护中 · 查询已临时降级</span>
          <span
            class="rounded-full border border-amber-300 bg-white/80 px-2 py-0.5 font-mono text-[10px] font-semibold text-amber-700"
          >
            {{ payload.status || 'MAINTENANCE_DEGRADED' }}
          </span>
        </div>
        <p class="mt-1 text-sm leading-relaxed text-amber-900">{{ payload.message }}</p>
      </div>
    </div>

    <div class="space-y-3 px-4 py-3.5">
      <div v-if="pools.length" class="space-y-2">
        <div class="text-[11px] font-semibold uppercase tracking-wider text-amber-700">
          受影响指标（已从召回与查询中临时摘除）
        </div>
        <ul class="space-y-1.5">
          <li
            v-for="pool in pools"
            :key="pool.pool_id"
            class="flex flex-wrap items-start gap-2 rounded-xl border border-amber-200 bg-white/85 px-3 py-2 text-xs"
          >
            <span class="rounded-full border border-amber-300 bg-amber-100 px-2 py-0.5 text-[10px] font-semibold text-amber-800">
              {{ tagText(pool) }}
            </span>
            <span class="font-semibold text-amber-950">{{ pool.pool_name || pool.pool_id }}</span>
            <span v-if="pool.matched_term" class="rounded bg-amber-50 px-1.5 py-0.5 text-[10px] text-amber-700">
              命中词：{{ pool.matched_term }}
            </span>
            <span class="w-full leading-relaxed text-amber-800">
              {{ pool.reason || '上游数据对象处于熔断维护状态' }}
            </span>
          </li>
        </ul>
      </div>
      <div v-else class="text-xs text-amber-800">
        相关指标上游数据对象处于熔断维护状态。
      </div>

      <div class="rounded-xl border border-amber-200 bg-amber-100/60 px-3 py-2 text-xs leading-relaxed text-amber-800">
        您可稍后重试{{ poolNames.length ? `「${poolNames.join('、')}」` : '该指标' }}查询，或先更换其他健康指标；
        上游表结构恢复并通过巡检后，系统会自动解除降级并恢复定时订阅推送。
      </div>

      <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] text-amber-700/80">
        <span class="break-all font-mono">trace_id: {{ payload.trace_id || '-' }}</span>
        <span>上游故障原因与受影响指标详见上方明细</span>
      </div>
    </div>
  </div>
</template>
