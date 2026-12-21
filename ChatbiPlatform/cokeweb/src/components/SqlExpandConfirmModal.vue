<script setup lang="ts">
import { computed } from 'vue'
import { Sparkles, X } from 'lucide-vue-next'
import CodeEditor from '@/components/CodeEditor.vue'
import type { SemanticColumnMeta } from '@/api/types'

const props = withDefaults(
  defineProps<{
    open: boolean
    expandedSql: string
    columns?: SemanticColumnMeta[]
    loading?: boolean
  }>(),
  {
    columns: () => [],
    loading: false,
  },
)

const emit = defineEmits<{
  (e: 'confirm', sql: string): void
  (e: 'cancel'): void
}>()

const previewSql = computed(() => props.expandedSql || '')
const previewColumns = computed(() => props.columns || [])
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/30 p-4 backdrop-blur-sm"
      @click.self="emit('cancel')"
    >
      <div class="flex max-h-[85vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div class="flex items-start gap-3">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-blue-50 text-blue-600">
              <Sparkles class="h-4 w-4" />
            </div>
            <div>
              <h3 class="text-base font-semibold text-slate-800">自动展开 SELECT * 为显式字段</h3>
              <p class="mt-1 text-xs leading-relaxed text-slate-500">
                检测到 SQL 包含 <code class="rounded bg-slate-100 px-1 font-mono text-[11px]">SELECT *</code>，是否自动转化为带
                <code class="rounded bg-slate-100 px-1 font-mono text-[11px]">/*字段注释*/</code>
                的显式 SELECT 语句？
              </p>
            </div>
          </div>
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 transition hover:border-slate-300 hover:text-slate-700"
            aria-label="关闭展开确认弹窗"
            @click="emit('cancel')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="custom-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto px-5 py-4">
          <div>
            <div class="mb-1.5 flex items-center justify-between text-[11px] text-slate-400">
              <span>转换后的显式 SELECT 语句预览（只读）</span>
              <span>共 {{ previewColumns.length }} 个输出列</span>
            </div>
            <div class="overflow-hidden rounded-xl border border-slate-200">
              <CodeEditor
                :model-value="previewSql"
                lang="sql"
                readonly
                :show-toolbar="false"
                min-height="150px"
                max-height="260px"
              />
            </div>
          </div>

          <div
            v-if="previewColumns.length"
            class="overflow-hidden rounded-xl border border-slate-100"
          >
            <div class="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_90px] gap-2 bg-slate-50 px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
              <span>物理列</span>
              <span>字段注释</span>
              <span>推断角色</span>
            </div>
            <div class="custom-scrollbar max-h-40 overflow-y-auto divide-y divide-slate-50">
              <div
                v-for="col in previewColumns"
                :key="col.physical_col"
                class="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_90px] items-center gap-2 px-3 py-1.5 text-[11px]"
              >
                <code class="truncate font-mono text-slate-700">{{ col.physical_col }}</code>
                <span class="truncate text-slate-500">{{ col.comment || '-' }}</span>
                <span
                  class="inline-flex w-fit rounded-full px-1.5 py-0.5 text-[10px] font-medium"
                  :class="
                    col.suggested_role === 'METRIC'
                      ? 'bg-amber-50 text-amber-700'
                      : 'bg-sky-50 text-sky-700'
                  "
                >
                  {{ col.suggested_role === 'METRIC' ? '度量' : '维度' }}
                </span>
              </div>
            </div>
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-end gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-3">
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-600 transition hover:border-slate-300 hover:text-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="loading"
            @click="emit('cancel')"
          >
            取消
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            :disabled="loading || !previewSql.trim()"
            @click="emit('confirm', previewSql)"
          >
            确认转化并填充
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
