<script setup lang="ts">
import { Building2, ChevronRight } from 'lucide-vue-next'
import type { StreamRoleClarificationPayload } from '@/api/queryStream'
import type { RoleClarifyOption } from '@/api/types'

const props = withDefaults(
  defineProps<{
    payload: StreamRoleClarificationPayload
    loading?: boolean
  }>(),
  {
    loading: false,
  },
)

const emit = defineEmits<{
  (event: 'select', value: RoleClarifyOption): void
}>()

function choose(option: RoleClarifyOption): void {
  if (props.loading) return
  emit('select', option)
}
</script>

<template>
  <div class="rounded-2xl border border-sky-200 bg-sky-50/70 p-4 shadow-sm">
    <div class="flex items-start gap-3">
      <div
        class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-sky-100 text-sky-700"
      >
        <Building2 class="h-4 w-4" />
      </div>
      <div class="min-w-0 flex-1">
        <div class="flex flex-wrap items-center gap-2">
          <span class="text-sm font-semibold text-sky-900">主体角色消歧 · 请确认查询角色</span>
          <span
            v-if="payload.entity_value"
            class="inline-flex items-center rounded-full border border-sky-200 bg-white px-2 py-0.5 text-[11px] font-medium text-sky-800"
          >
            识别主体：{{ payload.entity_value }}
          </span>
        </div>
        <p class="mt-1 text-xs leading-relaxed text-sky-800">
          {{ payload.message || '识别到多角色业务主体，请选择您想查询的角色：' }}
        </p>

        <div class="mt-3 flex flex-wrap gap-2">
          <button
            v-for="option in payload.role_options"
            :key="option.pool_id"
            type="button"
            :disabled="loading"
            class="group inline-flex items-center gap-2 rounded-xl border border-sky-200 bg-white px-3 py-2 text-left text-xs text-slate-700 shadow-sm transition hover:border-sky-400 hover:bg-sky-50 disabled:cursor-not-allowed disabled:opacity-50"
            @click="choose(option)"
          >
            <span class="font-medium text-sky-900">{{ option.label || option.pool_id }}</span>
            <ChevronRight
              class="h-3.5 w-3.5 shrink-0 text-sky-400 transition group-hover:translate-x-0.5 group-hover:text-sky-600"
            />
            <span class="font-mono text-[10px] text-slate-400">{{ option.pool_id }}</span>
          </button>
        </div>

        <div v-if="loading" class="mt-2 text-[11px] text-sky-600">
          正在按所选角色追问并重新生成查询…
        </div>
        <div class="mt-2 font-mono text-[10px] text-sky-400">
          trace_id: {{ payload.trace_id }}
        </div>
      </div>
    </div>
  </div>
</template>
