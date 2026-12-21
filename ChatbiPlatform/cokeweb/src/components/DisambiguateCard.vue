<script setup lang="ts">
import { reactive } from 'vue'
import type {
  AmbiguousFilter,
  StreamDisambiguatePayload,
} from '@/api/queryStream'

const props = defineProps<{
  payload: StreamDisambiguatePayload
  loading?: boolean
}>()

const emit = defineEmits<{
  (
    event: 'resolve',
    value: { dsl: Record<string, unknown>; reason: 'DISAMBIGUATE' },
  ): void
}>()

const selected = reactive<Record<number, string>>({})

interface LooseCondition {
  pool_id?: string
  op?: string
  value?: unknown[]
  [key: string]: unknown
}

function buildPatchedDsl(): Record<string, unknown> {
  const cloned = JSON.parse(JSON.stringify(props.payload.pending_dsl)) as Record<
    string,
    unknown
  >
  const filters = cloned.filters as
    | { conditions?: LooseCondition[]; [key: string]: unknown }
    | undefined
  const conditions = filters?.conditions || []
  for (const item of props.payload.ambiguous_filters) {
    const condition = conditions[item.filter_index]
    if (!condition) continue
    const chosen = selected[item.filter_index]
    if (!chosen) continue
    condition.pool_id = item.target_code_pool_id
    condition.op = 'EQ'
    condition.value = [chosen]
  }
  return cloned
}

function allResolved(): boolean {
  return props.payload.ambiguous_filters.every(
    (item) => !!selected[item.filter_index],
  )
}

function chooseCandidate(item: AmbiguousFilter, code: string): void {
  if (props.loading) return
  selected[item.filter_index] = code
  if (allResolved()) {
    emit('resolve', { dsl: buildPatchedDsl(), reason: 'DISAMBIGUATE' })
  }
}

function isChosen(item: AmbiguousFilter, code: string): boolean {
  return selected[item.filter_index] === code
}
</script>

<template>
  <div class="rounded-2xl border border-indigo-200 bg-indigo-50/70 p-4 shadow-sm">
    <div class="flex items-start gap-3">
      <div
        class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-100 text-indigo-700"
      >
        <svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <path
            stroke-linecap="round"
            stroke-linejoin="round"
            d="M7 8h10M7 12h6m-6 4h10M4 4h16v16H4z"
          />
        </svg>
      </div>
      <div class="min-w-0 flex-1">
        <div class="text-sm font-semibold text-indigo-900">实体消歧 · 请选择具体实体</div>
        <p class="mt-1 text-xs leading-relaxed text-indigo-700">{{ payload.message }}</p>

        <div
          v-for="item in payload.ambiguous_filters"
          :key="`${item.filter_index}-${item.pool_id}`"
          class="mt-3"
        >
          <div class="mb-1.5 text-[11px] font-medium text-indigo-800">
            原始输入「{{ item.raw_value }}」匹配到多个候选（点选后自动改写 DSL 并免 LLM 重查）：
          </div>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="candidate in item.candidates"
              :key="candidate.code"
              :disabled="loading"
              class="inline-flex items-center gap-2 rounded-xl border px-3 py-2 text-left text-xs transition disabled:cursor-not-allowed disabled:opacity-50"
              :class="
                isChosen(item, candidate.code)
                  ? 'border-indigo-500 bg-white text-indigo-900 shadow-sm'
                  : 'border-indigo-200 bg-white/80 text-slate-700 hover:border-indigo-400 hover:bg-white'
              "
              @click="chooseCandidate(item, candidate.code)"
            >
              <span class="font-mono text-[11px] text-indigo-600">{{ candidate.code }}</span>
              <span class="font-medium">{{ candidate.name || candidate.code }}</span>
              <span
                v-if="candidate.score !== undefined && candidate.score !== null"
                class="text-[10px] text-slate-400"
              >
                {{ Number(candidate.score).toFixed(2) }}
              </span>
            </button>
          </div>
        </div>

        <div v-if="loading" class="mt-2 text-[11px] text-indigo-600">
          正在按所选实体免 LLM 重查…
        </div>
        <div class="mt-2 font-mono text-[10px] text-indigo-400">
          trace_id: {{ payload.trace_id }}
        </div>
      </div>
    </div>
  </div>
</template>
