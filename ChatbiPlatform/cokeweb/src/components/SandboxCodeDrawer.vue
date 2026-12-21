<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { showToast } from '@/composables/useToast'

const props = defineProps<{
  code?: string | null
  analysisMode?: string | null
  insights?: string[]
}>()

const expanded = ref(false)

const isSandbox = computed(
  () => String(props.analysisMode || '').toUpperCase() === 'PYTHON_SANDBOX',
)
const hasCode = computed(() => Boolean(props.code && props.code.trim()))

watch(
  () => props.analysisMode,
  () => {
    expanded.value = false
  },
)

async function copyCode(): Promise<void> {
  if (!props.code) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(props.code)
    } else {
      const area = document.createElement('textarea')
      area.value = props.code
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      document.body.removeChild(area)
    }
    showToast('沙箱归因代码已复制到剪贴板')
  } catch {
    showToast('复制失败，请手动选择复制', 'error')
  }
}
</script>

<template>
  <div v-if="isSandbox" class="border-b border-violet-100 bg-violet-50/50 px-4 py-3">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <span
          class="inline-flex items-center gap-1.5 rounded-full border border-violet-300 bg-violet-100 px-2.5 py-1 text-[11px] font-semibold text-violet-700"
        >
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M8 9l-4 3 4 3m8-6l4 3-4 3M14 5l-4 14" />
          </svg>
          Python 沙箱归因
        </span>
        <span class="text-[11px] text-violet-600">
          输入数据已脱敏并经过 RLS 隔离，代码在受限子进程中执行
        </span>
      </div>
      <div v-if="hasCode" class="flex items-center gap-1.5">
        <button
          class="rounded-lg border border-violet-200 bg-white px-2.5 py-1 text-[11px] font-medium text-violet-700 transition hover:bg-violet-100"
          @click="expanded = !expanded"
        >
          {{ expanded ? '收起执行代码' : '查看脱敏执行代码' }}
        </button>
        <button
          class="rounded-lg border border-violet-200 bg-white px-2.5 py-1 text-[11px] font-medium text-violet-700 transition hover:bg-violet-100"
          @click="copyCode"
        >
          复制代码
        </button>
      </div>
    </div>

    <ul
      v-if="props.insights && props.insights.length"
      class="mt-2 space-y-1 rounded-xl border border-violet-100 bg-white/80 px-3 py-2 text-xs leading-relaxed text-slate-600"
    >
      <li v-for="(item, idx) in props.insights" :key="idx">· {{ item }}</li>
    </ul>

    <pre
      v-if="expanded && hasCode"
      class="custom-scrollbar mt-3 max-h-80 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-violet-100"
    >{{ props.code }}</pre>
  </div>
</template>
