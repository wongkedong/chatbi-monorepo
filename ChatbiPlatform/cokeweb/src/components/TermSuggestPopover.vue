<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { CornerDownLeft, Sparkles } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { SuggestTerm } from '@/api/types'

const props = defineProps<{
  open: boolean
  query: string
}>()

const emit = defineEmits<{
  (e: 'select', term: SuggestTerm): void
  (e: 'close'): void
}>()

const items = ref<SuggestTerm[]>([])
const loading = ref(false)
const activeIndex = ref(0)
let debounceTimer: ReturnType<typeof setTimeout> | null = null
let requestSeq = 0

async function loadTerms(keyword: string): Promise<void> {
  const seq = ++requestSeq
  loading.value = true
  try {
    const response = await api.fetchSuggestTerms(keyword, 10)
    if (seq !== requestSeq) return
    items.value = Array.isArray(response.items) ? response.items : []
    activeIndex.value = 0
  } catch {
    if (seq !== requestSeq) return
    items.value = []
    activeIndex.value = 0
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

watch(
  () => [props.open, props.query] as const,
  ([open, keyword]) => {
    if (debounceTimer) {
      clearTimeout(debounceTimer)
      debounceTimer = null
    }
    if (!open) {
      requestSeq += 1
      loading.value = false
      items.value = []
      activeIndex.value = 0
      return
    }
    loading.value = true
    debounceTimer = setTimeout(() => {
      void loadTerms(keyword.trim())
    }, 180)
  },
  { immediate: true },
)

function moveActive(delta: number): void {
  if (!items.value.length) return
  const size = items.value.length
  activeIndex.value = (activeIndex.value + delta + size) % size
}

function choose(index?: number): void {
  const targetIndex = typeof index === 'number' ? index : activeIndex.value
  const term = items.value[targetIndex]
  if (!term) return
  emit('select', term)
  emit('close')
}

function handleWindowKeydown(event: KeyboardEvent): void {
  if (!props.open) return
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    event.stopPropagation()
    moveActive(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    event.stopPropagation()
    moveActive(-1)
  } else if (event.key === 'Enter') {
    if (!items.value.length) return
    event.preventDefault()
    event.stopPropagation()
    choose()
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    emit('close')
  }
}

onMounted(() => {
  window.addEventListener('keydown', handleWindowKeydown, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleWindowKeydown, true)
  if (debounceTimer) clearTimeout(debounceTimer)
})
</script>

<template>
  <Transition name="fade">
    <div
      v-if="open"
      class="absolute bottom-full left-0 z-30 mb-2 w-full max-w-2xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-xl"
    >
      <div class="flex items-center justify-between gap-2 border-b border-slate-100 px-3 py-2 text-[11px] text-slate-400">
        <span class="inline-flex items-center gap-1.5">
          <Sparkles class="h-3.5 w-3.5 text-blue-500" />
          快捷联想 · 输入 / 唤起指标与公式
        </span>
        <span class="hidden items-center gap-1 sm:inline-flex">
          ↑↓ 选择 · Enter 插入 · Esc 关闭
        </span>
      </div>

      <div v-if="loading" class="px-3 py-4 text-xs text-slate-400">正在匹配指标与公式…</div>
      <div v-else-if="!items.length" class="px-3 py-4 text-xs text-slate-400">
        未找到匹配的指标/公式，可继续输入关键词或直接输入问题
      </div>
      <div v-else class="custom-scrollbar max-h-72 overflow-y-auto p-1.5">
        <button
          v-for="(item, index) in items"
          :key="item.pool_id"
          type="button"
          class="flex w-full items-start justify-between gap-3 rounded-xl px-2.5 py-2 text-left transition"
          :class="index === activeIndex ? 'bg-blue-50' : 'hover:bg-slate-50'"
          @mousedown.prevent="choose(index)"
          @mouseenter="activeIndex = index"
        >
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="text-sm font-medium text-slate-800">{{ item.label }}</span>
              <span
                class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                :class="
                  item.term_type === 'FORMULA'
                    ? 'border-violet-200 bg-violet-50 text-violet-700'
                    : 'border-blue-200 bg-blue-50 text-blue-700'
                "
              >
                {{ item.term_type === 'FORMULA' ? '公式' : '指标' }}
              </span>
              <span class="truncate text-[11px] text-slate-400">{{ item.domain_name }}</span>
            </div>
            <div class="mt-0.5 line-clamp-1 text-xs text-slate-500">
              <span class="text-slate-400">{{ item.hint }}</span>
            </div>
          </div>
          <span
            v-if="index === activeIndex"
            class="mt-1 inline-flex shrink-0 items-center gap-1 font-mono text-[10px] text-blue-500"
          >
            <CornerDownLeft class="h-3 w-3" />
            插入
          </span>
          <span v-else class="mt-1 shrink-0 font-mono text-[10px] text-slate-300">
            {{ item.pool_id }}
          </span>
        </button>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.fade-enter-active,
.fade-leave-active {
  transition: opacity 0.12s ease, transform 0.12s ease;
}
.fade-enter-from,
.fade-leave-to {
  opacity: 0;
  transform: translateY(4px);
}
</style>
