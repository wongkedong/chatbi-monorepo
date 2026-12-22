<script setup lang="ts">
import { computed } from 'vue'
import type { StageStep } from '@/api/queryStream'
import type { ExecutionStep } from '@/api/types'

const LEGACY_STEPS: { step: StageStep; label: string }[] = [
  { step: 'PARSING_DSL', label: '解析意图' },
  { step: 'COMPILING_SQL', label: '编译 SQL' },
  { step: 'EXECUTING_SQL', label: '执行查询' },
  { step: 'GENERATING_SUMMARY', label: '生成解读' },
]

const props = withDefaults(
  defineProps<{
    steps?: ExecutionStep[]
    currentStep?: StageStep | null
    completedSteps?: StageStep[]
    message?: string
  }>(),
  {
    steps: () => [],
    currentStep: null,
    completedSteps: () => [],
    message: '',
  },
)

const completedCount = computed(
  () => props.steps.filter((step) => step.status === 'done' || step.status === 'branch').length,
)

const activeStep = computed<ExecutionStep | null>(() => {
  if (!props.steps.length) return null
  return (
    props.steps.find((step) => step.status === 'running') ||
    props.steps.find((step) => step.status === 'pending') ||
    props.steps[props.steps.length - 1] ||
    null
  )
})

const progressPercent = computed(() => {
  if (!props.steps.length) return 0
  return Math.min(100, Math.round((completedCount.value / props.steps.length) * 100))
})

const legacyLabel = computed(() => {
  const item = LEGACY_STEPS.find((entry) => entry.step === props.currentStep)
  return item?.label || '正在处理'
})
</script>

<template>
  <div class="rounded-xl border border-blue-100 bg-blue-50/60 px-3 py-2">
    <div v-if="steps.length" class="flex min-w-0 items-center gap-2 text-xs">
      <span class="relative flex h-3.5 w-3.5 shrink-0 items-center justify-center">
        <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-60" />
        <span class="relative inline-flex h-2 w-2 rounded-full bg-blue-600" />
      </span>
      <span class="shrink-0 font-medium text-blue-700">
        {{ activeStep?.title || '准备执行' }}
      </span>
      <span class="shrink-0 font-mono text-[10px] text-blue-500">
        {{ completedCount }}/{{ steps.length }}
      </span>
      <span v-if="message" class="min-w-0 flex-1 truncate text-[11px] text-blue-600/80">
        {{ message }}
      </span>
      <div class="ml-auto hidden h-1 w-20 shrink-0 overflow-hidden rounded-full bg-blue-100 sm:block">
        <div class="h-full rounded-full bg-blue-500 transition-all" :style="{ width: `${progressPercent}%` }" />
      </div>
    </div>
    <div v-else class="flex min-w-0 items-center gap-2 text-xs">
      <span class="relative flex h-3.5 w-3.5 shrink-0 items-center justify-center">
        <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-60" />
        <span class="relative inline-flex h-2 w-2 rounded-full bg-blue-600" />
      </span>
      <span class="font-medium text-blue-700">{{ legacyLabel }}</span>
      <span v-if="message" class="min-w-0 flex-1 truncate text-[11px] text-blue-600/80">{{ message }}</span>
    </div>
  </div>
</template>
