<script setup lang="ts">
import { computed } from 'vue'
import { TriangleAlert } from 'lucide-vue-next'
import type { AffectedNode, ImpactAssessmentResponse } from '@/api/types'

const props = withDefaults(
  defineProps<{
    open: boolean
    title?: string
    actionLabel?: string
    targetName?: string
    result?: ImpactAssessmentResponse | null
    submitting?: boolean
  }>(),
  {
    title: '保存前影响预警',
    actionLabel: '确认继续',
    targetName: '',
    result: null,
    submitting: false,
  },
)

const emit = defineEmits<{
  (event: 'cancel'): void
  (event: 'confirm'): void
}>()

const riskLevel = computed(() => String(props.result?.risk_level || 'LOW').toUpperCase())

const riskClass = computed(() => {
  if (riskLevel.value === 'HIGH') return 'border-rose-300 bg-rose-50 text-rose-700'
  if (riskLevel.value === 'MEDIUM') return 'border-amber-300 bg-amber-50 text-amber-700'
  return 'border-emerald-300 bg-emerald-50 text-emerald-700'
})

function affectedLabel(item: AffectedNode): string {
  return String(
    item.label ||
      item.pool_name ||
      item.obj_name ||
      item.sub_name ||
      item.fav_name ||
      item.node_id ||
      '',
  )
}

const affectedGroups = computed<Array<{ key: string; title: string; items: AffectedNode[] }>>(() => {
  const current = props.result
  if (!current) return []
  const groups = [
    { key: 'objects', title: '受影响数据对象', items: current.affected_objects || [] },
    { key: 'pools', title: '受影响基础语义字段', items: current.affected_field_pools || [] },
    { key: 'formulas', title: '受影响衍生公式池', items: current.affected_formula_pools || [] },
    { key: 'subscriptions', title: '受影响定时订阅', items: current.affected_subscriptions || [] },
    { key: 'favorites', title: '受影响常用收藏', items: current.affected_favorites || [] },
  ]
  return groups.filter((group) => group.items.length > 0)
})
</script>

<template>
  <div
    v-if="props.open"
    class="fixed inset-0 z-[70] flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
    @click.self="emit('cancel')"
  >
    <div class="fade-in flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl bg-white shadow-2xl">
      <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
        <div class="flex items-start gap-2.5">
          <span class="mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border border-amber-200 bg-amber-50 text-amber-700">
            <TriangleAlert class="h-4 w-4" />
          </span>
          <div>
            <h3 class="text-base font-semibold text-slate-900">{{ props.title }}</h3>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">
              系统在提交前静默检测到该变更具有扩大影响，请确认受影响清单后决定是否继续。
            </p>
          </div>
        </div>
        <button
          type="button"
          class="text-xl leading-none text-slate-400 hover:text-slate-600"
          @click="emit('cancel')"
        >
          &times;
        </button>
      </div>

      <div class="custom-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4">
        <div
          v-if="props.result"
          class="rounded-xl border px-3.5 py-3 text-xs leading-relaxed"
          :class="
            riskLevel === 'HIGH'
              ? 'border-rose-200 bg-rose-50/70 text-rose-800'
              : 'border-amber-200 bg-amber-50/70 text-amber-800'
          "
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="font-semibold">
              爆炸半径预警 · {{ props.targetName || props.result.node_id }}
            </div>
            <span class="rounded-full border px-2.5 py-0.5 text-[11px] font-bold" :class="riskClass">
              风险等级 {{ riskLevel }}
            </span>
          </div>
          <p class="mt-1.5">{{ props.result.summary }}</p>
        </div>

        <div v-if="props.result && (props.result.risk_reasons || []).length" class="space-y-1">
          <div
            v-for="(reason, idx) in props.result.risk_reasons"
            :key="idx"
            class="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-[11px] leading-relaxed text-slate-600"
          >
            · {{ reason }}
          </div>
        </div>

        <div v-if="props.result" class="grid grid-cols-2 gap-1.5 text-[11px] sm:grid-cols-4">
          <div class="rounded-lg border border-indigo-100 bg-indigo-50/60 px-2 py-1.5">
            <div class="text-slate-500">数据对象</div>
            <div class="text-base font-bold text-indigo-700">
              {{ (props.result.affected_objects || []).length }}
            </div>
          </div>
          <div class="rounded-lg border border-emerald-100 bg-emerald-50/60 px-2 py-1.5">
            <div class="text-slate-500">基础语义字段</div>
            <div class="text-base font-bold text-emerald-700">
              {{ (props.result.affected_field_pools || []).length }}
            </div>
          </div>
          <div class="rounded-lg border border-violet-100 bg-violet-50/60 px-2 py-1.5">
            <div class="text-slate-500">衍生公式池</div>
            <div class="text-base font-bold text-violet-700">
              {{ (props.result.affected_formula_pools || []).length }}
            </div>
          </div>
          <div class="rounded-lg border border-amber-100 bg-amber-50/60 px-2 py-1.5">
            <div class="text-slate-500">定时订阅</div>
            <div class="text-base font-bold text-amber-700">
              {{ (props.result.affected_subscriptions || []).length }}
            </div>
          </div>
        </div>

        <div v-if="affectedGroups.length" class="space-y-2.5">
          <div v-for="group in affectedGroups" :key="group.key">
            <div class="mb-1 text-[11px] font-semibold text-slate-500">
              {{ group.title }}（{{ group.items.length }}）
            </div>
            <ul class="space-y-1">
              <li
                v-for="item in group.items"
                :key="`${item.node_type}:${item.node_id}`"
                class="flex flex-wrap items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-[11px] text-slate-700"
              >
                <span class="font-medium">{{ affectedLabel(item) }}</span>
                <span class="break-all font-mono text-[10px] text-slate-400">{{ item.node_id }}</span>
                <span
                  v-if="group.key === 'subscriptions'"
                  class="rounded-full bg-amber-50 px-1.5 py-0.5 text-[10px] text-amber-700"
                >
                  启用中的定时订阅将受影响
                </span>
              </li>
            </ul>
          </div>
        </div>
        <div
          v-else-if="props.result"
          class="rounded-xl border border-dashed border-slate-200 px-3 py-4 text-center text-xs text-slate-400"
        >
          未检测到下游受影响对象。
        </div>
      </div>

      <div class="flex items-center justify-between gap-2 border-t border-slate-100 px-5 py-3.5">
        <span class="text-[11px] text-slate-400">
          建议先评估影响范围，必要时先通知相关订阅负责人。
        </span>
        <div class="flex gap-2">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50 disabled:opacity-50"
            :disabled="props.submitting"
            @click="emit('cancel')"
          >
            取消
          </button>
          <button
            type="button"
            class="rounded-xl bg-rose-600 px-4 py-2 text-sm font-medium text-white hover:bg-rose-700 disabled:opacity-50"
            :disabled="props.submitting"
            @click="emit('confirm')"
          >
            {{ props.submitting ? '提交中…' : props.actionLabel }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
