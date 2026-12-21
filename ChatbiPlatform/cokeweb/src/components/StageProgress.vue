<script setup lang="ts">
import { computed } from 'vue'
import type { StageStep } from '@/api/queryStream'

const STEPS: { step: StageStep; label: string }[] = [
  { step: 'PARSING_DSL', label: '解析意图' },
  { step: 'COMPILING_SQL', label: '编译 SQL' },
  { step: 'EXECUTING_SQL', label: '执行查询' },
  { step: 'GENERATING_SUMMARY', label: '生成解读' },
]

const props = defineProps<{
  currentStep: StageStep | null
  completedSteps: StageStep[]
  message?: string
}>()

const activeIndex = computed<number>(() => {
  if (!props.currentStep) return -1
  return STEPS.findIndex((item) => item.step === props.currentStep)
})

function stateOf(step: StageStep, index: number): 'done' | 'active' | 'pending' {
  if (props.completedSteps.includes(step)) return 'done'
  if (props.currentStep === step) return 'active'
  if (activeIndex.value > index) return 'done'
  return 'pending'
}
</script>

<template>
  <div class="rounded-xl border border-blue-100 bg-blue-50/60 px-3.5 py-3">
    <div class="flex flex-wrap items-center gap-2">
      <template v-for="(item, idx) in STEPS" :key="item.step">
        <div class="inline-flex items-center gap-1.5">
          <span
            class="flex h-5 w-5 items-center justify-center rounded-full border text-[10px] font-semibold"
            :class="{
              'border-emerald-300 bg-emerald-100 text-emerald-700': stateOf(item.step, idx) === 'done',
              'border-blue-500 bg-blue-600 text-white': stateOf(item.step, idx) === 'active',
              'border-slate-200 bg-white text-slate-400': stateOf(item.step, idx) === 'pending',
            }"
          >
            <svg
              v-if="stateOf(item.step, idx) === 'done'"
              class="h-3 w-3"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="3"
            >
              <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
            </svg>
            <svg
              v-else-if="stateOf(item.step, idx) === 'active'"
              class="spin h-3 w-3"
              viewBox="0 0 24 24"
              fill="none"
            >
              <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4" />
              <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v4a4 4 0 00-4 4H4z" />
            </svg>
            <span v-else>{{ idx + 1 }}</span>
          </span>
          <span
            class="text-xs font-medium"
            :class="{
              'text-emerald-700': stateOf(item.step, idx) === 'done',
              'text-blue-700': stateOf(item.step, idx) === 'active',
              'text-slate-400': stateOf(item.step, idx) === 'pending',
            }"
          >
            {{ item.label }}
          </span>
        </div>
        <div
          v-if="idx < STEPS.length - 1"
          class="hidden h-px w-5 sm:block"
          :class="stateOf(item.step, idx) === 'done' ? 'bg-emerald-300' : 'bg-slate-200'"
        />
      </template>
    </div>
    <div v-if="props.message" class="mt-2 text-[11px] text-blue-600">{{ props.message }}</div>
  </div>
</template>
