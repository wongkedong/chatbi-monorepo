<script setup lang="ts">
import { computed } from 'vue'
import { RefreshCw, SlidersHorizontal } from 'lucide-vue-next'
import type { AlternativeInterpretation } from '@/api/types'

const props = withDefaults(
  defineProps<{
    alternatives: AlternativeInterpretation[]
    activeLabel?: string | null
    loading?: boolean
  }>(),
  {
    activeLabel: null,
    loading: false,
  },
)

const emit = defineEmits<{
  (e: 'select', alternative: AlternativeInterpretation): void
  (e: 'reset'): void
}>()

const visibleAlternatives = computed(() =>
  (props.alternatives || []).filter(
    (item) => item && item.label && item.dsl && typeof item.dsl === 'object',
  ),
)

function isActive(item: AlternativeInterpretation): boolean {
  return Boolean(props.activeLabel) && props.activeLabel === item.label
}
</script>

<template>
  <div
    v-if="visibleAlternatives.length"
    class="flex flex-wrap items-center gap-2 border-b border-sky-100 bg-sky-50/60 px-4 py-2 text-[11px] text-slate-500"
  >
    <span class="inline-flex items-center gap-1 font-medium text-sky-700">
      <SlidersHorizontal class="h-3.5 w-3.5" />
      口径切换
    </span>
    <span class="text-slate-500">
      {{ activeLabel ? `当前按「${activeLabel}」展示` : '当前按默认口径展示' }}
    </span>
    <span class="text-slate-300">·</span>
    <button
      v-for="item in visibleAlternatives"
      :key="item.label"
      type="button"
      :disabled="loading || isActive(item)"
      :title="item.description || item.label"
      class="inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 font-medium transition disabled:cursor-not-allowed disabled:opacity-60"
      :class="
        isActive(item)
          ? 'border-sky-300 bg-white text-sky-700 shadow-sm'
          : 'border-sky-200 bg-white/80 text-sky-700 hover:border-sky-300 hover:bg-white'
      "
      @click="emit('select', item)"
    >
      <RefreshCw v-if="loading" class="h-3 w-3 animate-spin" />
      {{ item.label }}
    </button>
    <button
      v-if="activeLabel"
      type="button"
      :disabled="loading"
      class="rounded-full border border-slate-200 bg-white px-2.5 py-0.5 font-medium text-slate-600 transition hover:border-slate-300 hover:text-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
      @click="emit('reset')"
    >
      恢复默认口径
    </button>
  </div>
</template>
