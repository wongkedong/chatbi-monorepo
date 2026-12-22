<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { ChevronRight, Search, X } from 'lucide-vue-next'
import type { NavGroup, RouteKey } from '@/router'

const props = defineProps<{
  open: boolean
  groups: NavGroup[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'select', key: RouteKey): void
}>()

const query = ref('')
const activeIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)

interface PaletteEntry {
  key: RouteKey
  label: string
  description: string
  groupLabel: string
  path: string
  keywords: string[]
}

const allEntries = computed<PaletteEntry[]>(() =>
  props.groups.flatMap((group) =>
    group.items.map((item) => ({
      key: item.key,
      label: item.label,
      description: item.description,
      groupLabel: group.label,
      path: item.path,
      keywords: item.keywords,
    })),
  ),
)

const filteredEntries = computed<PaletteEntry[]>(() => {
  const keyword = query.value.trim().toLowerCase()
  if (!keyword) return allEntries.value
  return allEntries.value.filter((entry) => {
    const haystack = [
      entry.label,
      entry.groupLabel,
      entry.description,
      entry.path,
      ...entry.keywords,
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(keyword)
  })
})

watch(
  () => props.open,
  (open) => {
    if (!open) return
    query.value = ''
    activeIndex.value = 0
    void nextTick(() => inputRef.value?.focus())
  },
)

watch(filteredEntries, (entries) => {
  if (activeIndex.value >= entries.length) activeIndex.value = Math.max(0, entries.length - 1)
})

function moveActive(step: number): void {
  const total = filteredEntries.value.length
  if (!total) return
  activeIndex.value = (activeIndex.value + step + total) % total
}

function choose(entry: PaletteEntry): void {
  emit('select', entry.key)
  emit('close')
}

function handleKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    moveActive(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    moveActive(-1)
  } else if (event.key === 'Enter') {
    const target = filteredEntries.value[activeIndex.value]
    if (target) {
      event.preventDefault()
      choose(target)
    }
  } else if (event.key === 'Escape') {
    event.preventDefault()
    emit('close')
  }
}
</script>

<template>
  <Transition name="palette-fade">
    <div
      v-if="open"
      class="fixed inset-0 z-[70] flex items-start justify-center bg-slate-900/30 px-4 pt-[12vh] backdrop-blur-[2px]"
      @click.self="emit('close')"
    >
      <div class="w-full max-w-xl overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div class="flex items-center gap-2.5 border-b border-slate-100 px-4 py-3">
          <Search class="h-4 w-4 shrink-0 text-slate-400" />
          <input
            ref="inputRef"
            v-model="query"
            type="text"
            class="min-w-0 flex-1 bg-transparent text-sm text-slate-800 outline-none placeholder:text-slate-400"
            placeholder="搜索功能模块，如：数据源、数据对象、业务规则、问答样例、血缘…"
            aria-label="快捷跳转搜索"
            @keydown="handleKeydown"
          />
          <button
            type="button"
            class="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-600"
            title="关闭"
            aria-label="关闭快捷跳转"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="custom-scrollbar max-h-[52vh] overflow-y-auto p-2">
          <button
            v-for="(entry, index) in filteredEntries"
            :key="entry.key"
            type="button"
            class="flex w-full items-center gap-3 rounded-xl px-3 py-2.5 text-left transition"
            :class="
              index === activeIndex
                ? 'bg-blue-50 text-blue-800'
                : 'text-slate-700 hover:bg-slate-50'
            "
            @mouseenter="activeIndex = index"
            @click="choose(entry)"
          >
            <div class="min-w-0 flex-1">
              <div class="flex items-center gap-2">
                <span class="truncate text-sm font-medium">{{ entry.label }}</span>
                <span class="shrink-0 rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                  {{ entry.groupLabel }}
                </span>
              </div>
              <div class="mt-0.5 truncate text-[11px] text-slate-500">
                {{ entry.description }}
              </div>
            </div>
            <ChevronRight class="h-4 w-4 shrink-0 text-slate-300" />
          </button>

          <div
            v-if="filteredEntries.length === 0"
            class="px-4 py-10 text-center text-xs text-slate-400"
          >
            未找到匹配的功能模块
          </div>
        </div>

        <div class="flex items-center justify-between border-t border-slate-100 bg-slate-50 px-4 py-2 text-[11px] text-slate-500">
          <span>↑↓ 选择 · Enter 跳转 · Esc 关闭</span>
          <span class="font-mono">Ctrl / ⌘ + K</span>
        </div>
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.palette-fade-enter-active,
.palette-fade-leave-active {
  transition: opacity 0.15s ease;
}
.palette-fade-enter-from,
.palette-fade-leave-to {
  opacity: 0;
}
.palette-fade-enter-active > div,
.palette-fade-leave-active > div {
  transition: transform 0.16s ease;
}
.palette-fade-enter-from > div,
.palette-fade-leave-to > div {
  transform: translateY(-6px) scale(0.985);
}
</style>
