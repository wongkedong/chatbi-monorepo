<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { Check, ChevronDown } from 'lucide-vue-next'
import type { ExecutionStep } from '@/api/types'

const props = withDefaults(
  defineProps<{
    steps: ExecutionStep[]
    totalLatencyMs?: number | null
    finished?: boolean
    question?: string | null
  }>(),
  {
    totalLatencyMs: null,
    finished: false,
    question: null,
  },
)

const expanded = ref(false)
const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

const isRunning = computed(() => props.steps.some((step) => step.status === 'running'))

function startTimer(): void {
  if (timer) return
  now.value = Date.now()
  timer = setInterval(() => {
    now.value = Date.now()
  }, 100)
}

function stopTimer(): void {
  if (!timer) return
  clearInterval(timer)
  timer = null
}

watch(
  isRunning,
  (running) => {
    if (running) startTimer()
    else stopTimer()
  },
  { immediate: true },
)

watch(
  () => props.finished,
  (finished) => {
    if (finished) {
      expanded.value = false
      stopTimer()
    }
  },
)

onUnmounted(stopTimer)

const completedSteps = computed(() =>
  props.steps.filter((step) => step.status === 'done' || step.status === 'branch'),
)
const completedCount = computed(() => completedSteps.value.length)
const allCompleted = computed(
  () => props.steps.length > 0 && completedCount.value === props.steps.length,
)

const earliestStartedAt = computed(() => {
  const starts = props.steps
    .map((step) => step.started_at)
    .filter((value): value is number => typeof value === 'number')
  return starts.length ? Math.min(...starts) : now.value
})

const runningElapsedMs = computed(() => Math.max(0, now.value - earliestStartedAt.value))

const sumStepLatency = computed(() =>
  props.steps.reduce(
    (total, step) =>
      total +
      (step.status === 'done' || step.status === 'branch' || step.status === 'error'
        ? Math.max(0, Number(step.latency_ms) || 0)
        : 0),
    0,
  ),
)

const totalLatency = computed(() => {
  if (isRunning.value) return runningElapsedMs.value
  if (typeof props.totalLatencyMs === 'number' && props.totalLatencyMs >= 0) {
    return props.totalLatencyMs
  }
  return sumStepLatency.value
})

const formatSeconds = (ms: number): string => `${(Math.max(0, ms) / 1000).toFixed(1)}s`

function stepElapsed(step: ExecutionStep): string {
  if (step.status === 'running' && step.started_at) {
    return formatSeconds(now.value - step.started_at)
  }
  if (step.status === 'done' || step.status === 'branch' || step.status === 'error') {
    return formatSeconds(step.latency_ms)
  }
  return ''
}

function stepCardClass(step: ExecutionStep): string {
  if (step.status === 'running') return 'border-blue-300 bg-blue-50/70 shadow-sm'
  if (step.status === 'done' || step.status === 'branch') return 'border-emerald-200 bg-emerald-50/40'
  if (step.status === 'error') return 'border-rose-200 bg-rose-50/60'
  return 'border-slate-200 bg-slate-50/60'
}

function stepTitleClass(step: ExecutionStep): string {
  if (step.status === 'running') return 'text-blue-800'
  if (step.status === 'done' || step.status === 'branch') return 'text-slate-800'
  if (step.status === 'error') return 'text-rose-700'
  return 'text-slate-400'
}

function stepRewrittenNote(step: ExecutionStep): string {
  if (step.step_key !== 'SEMANTIC_PARSE') return ''
  const rewritten = String(step.rewritten_question || '').trim()
  if (!rewritten) return ''
  const original = String(props.question || '').trim()
  if (original && rewritten === original) return ''
  return rewritten
}

const collapsedSummary = computed(() => {
  const desc = allCompleted.value
    ? `${props.steps.length} 步安全校验通过`
    : `已完成 ${completedCount.value}/${props.steps.length} 步`
  return `总耗时 ${formatSeconds(totalLatency.value)} · ${desc} · 展开执行轨迹`
})
</script>

<template>
  <div v-if="steps.length" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
    <!-- 运行中：横向 5 节点流程图 + 实时秒表 -->
    <div v-if="!finished || isRunning" class="p-3">
      <div class="mb-2 flex items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-medium text-slate-700">
          <span
            class="flex h-2 w-2 rounded-full"
            :class="isRunning ? 'animate-pulse bg-blue-600' : 'bg-slate-300'"
          />
          {{ isRunning ? '实时执行流程' : '准备执行安全校验流程' }}
        </div>
        <span class="font-mono text-[11px] text-slate-400">
          总耗时 {{ formatSeconds(totalLatency) }}
        </span>
      </div>

      <div class="flex flex-wrap items-stretch gap-y-2">
        <template v-for="(step, index) in steps" :key="step.step_key">
          <div
            class="min-w-[132px] flex-1 rounded-xl border px-2.5 py-2 transition"
            :class="stepCardClass(step)"
          >
            <div class="flex items-center gap-1.5">
              <Check
                v-if="step.status === 'done' || step.status === 'branch'"
                class="h-4 w-4 shrink-0 text-emerald-600"
              />
              <span
                v-else-if="step.status === 'running'"
                class="relative flex h-4 w-4 shrink-0 items-center justify-center"
              >
                <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-60" />
                <span class="relative inline-flex h-2.5 w-2.5 rounded-full bg-blue-600" />
              </span>
              <span
                v-else-if="step.status === 'error'"
                class="flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-rose-500 text-[10px] font-bold text-white"
              >
                !
              </span>
              <span
                v-else
                class="flex h-4 w-4 shrink-0 items-center justify-center rounded-full border border-slate-300 text-[10px] font-medium text-slate-400"
              >
                {{ step.step_index }}
              </span>
              <span class="truncate text-xs font-semibold" :class="stepTitleClass(step)">
                {{ step.title }}
              </span>
              <span
                v-if="stepElapsed(step)"
                class="ml-auto shrink-0 font-mono text-[10px] tabular-nums text-slate-400"
              >
                {{ stepElapsed(step) }}
              </span>
            </div>

            <div
              v-if="step.summary || step.message"
              class="mt-1 line-clamp-2 text-[11px] leading-snug"
              :class="step.status === 'running' ? 'text-blue-700' : 'text-slate-500'"
            >
              {{ step.summary || step.message }}
            </div>

            <div
              v-if="stepRewrittenNote(step)"
              class="mt-1.5 rounded-lg border border-blue-100 bg-blue-50/80 px-2 py-1 text-[11px] leading-snug text-blue-700"
            >
              <span class="font-medium">已结合上轮理解为：</span>{{ stepRewrittenNote(step) }}
            </div>

            <div
              v-if="step.branch_badge || step.detail_tags.length"
              class="mt-1.5 flex flex-wrap items-center gap-1"
            >
              <span
                v-if="step.branch_badge"
                class="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700"
              >
                {{ step.branch_badge }}
              </span>
              <span
                v-for="tag in step.detail_tags.slice(0, 2)"
                :key="tag"
                class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500"
              >
                {{ tag }}
              </span>
            </div>
          </div>
          <div
            v-if="index < steps.length - 1"
            class="hidden h-px w-3 self-center bg-slate-200 lg:block"
          />
        </template>
      </div>
    </div>

    <!-- 完成后展开：逐项回看耗时与详情标签 -->
    <div v-else-if="expanded" class="p-3">
      <div class="mb-2 flex items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-medium text-slate-700">
          <Check class="h-3.5 w-3.5 text-emerald-600" />
          执行轨迹详情
          <span class="font-mono text-[11px] font-normal text-slate-400">
            总耗时 {{ formatSeconds(totalLatency) }}
          </span>
        </div>
        <button
          type="button"
          class="rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-slate-800"
          @click="expanded = false"
        >
          收起轨迹
        </button>
      </div>
      <div class="space-y-2">
        <div
          v-for="step in steps"
          :key="step.step_key"
          class="rounded-xl border px-3 py-2"
          :class="stepCardClass(step)"
        >
          <div class="flex flex-wrap items-center gap-1.5">
            <Check
              v-if="step.status === 'done' || step.status === 'branch'"
              class="h-3.5 w-3.5 shrink-0 text-emerald-600"
            />
            <span
              v-else
              class="flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full border border-slate-300 text-[9px] font-medium text-slate-400"
            >
              {{ step.step_index }}
            </span>
            <span class="text-xs font-semibold" :class="stepTitleClass(step)">
              {{ step.title }}
            </span>
            <span
              v-if="step.branch_badge"
              class="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700"
            >
              {{ step.branch_badge }}
            </span>
            <span class="ml-auto font-mono text-[10px] tabular-nums text-slate-400">
              {{ stepElapsed(step) || '0.0s' }}
            </span>
          </div>
          <div
            v-if="step.summary || step.message"
            class="mt-1 text-xs leading-relaxed text-slate-600"
          >
            {{ step.summary || step.message }}
          </div>
          <div
            v-if="stepRewrittenNote(step)"
            class="mt-1.5 rounded-lg border border-blue-100 bg-blue-50/80 px-2 py-1 text-[11px] leading-snug text-blue-700"
          >
            <span class="font-medium">已结合上轮理解为：</span>{{ stepRewrittenNote(step) }}
          </div>
          <div v-if="step.detail_tags.length" class="mt-1.5 flex flex-wrap gap-1">
            <span
              v-for="tag in step.detail_tags"
              :key="tag"
              class="rounded-md bg-white/80 px-1.5 py-0.5 text-[10px] text-slate-500"
            >
              {{ tag }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- 完成后自动折叠为浅灰摘要条 -->
    <button
      v-else
      type="button"
      class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-xs text-slate-500 transition hover:bg-slate-50"
      @click="expanded = true"
    >
      <span class="flex min-w-0 items-center gap-2">
        <Check class="h-3.5 w-3.5 shrink-0 text-emerald-500" />
        <span class="truncate">{{ collapsedSummary }}</span>
      </span>
      <ChevronDown class="h-3.5 w-3.5 shrink-0 text-slate-400" />
    </button>
  </div>
</template>
