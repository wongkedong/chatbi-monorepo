<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Copy, Download, Table2 } from 'lucide-vue-next'
import { showToast } from '@/composables/useToast'

const props = defineProps<{
  columns: string[]
  rows: Record<string, unknown>[]
  traceId?: string
  maskedColumns?: string[]
}>()

const sortColumn = ref<string>(props.columns[0] ?? '')
const sortDir = ref<'asc' | 'desc'>('asc')
const showColorMode = ref(true)

watch(
  () => [props.traceId, props.columns.join('|')],
  () => {
    sortColumn.value = props.columns[0] ?? ''
    sortDir.value = 'asc'
  },
)

function isMasked(column: string): boolean {
  return Array.isArray(props.maskedColumns) && props.maskedColumns.includes(column)
}

function toggleSort(column: string): void {
  if (sortColumn.value === column) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortColumn.value = column
    sortDir.value = 'asc'
  }
}

const sortedRows = computed<Record<string, unknown>[]>(() => {
  if (!sortColumn.value) return props.rows
  const column = sortColumn.value
  const direction = sortDir.value === 'desc' ? -1 : 1
  return props.rows.slice().sort((a, b) => {
    const va = a[column]
    const vb = b[column]
    if (va === null || va === undefined) return 1
    if (vb === null || vb === undefined) return -1
    if (typeof va === 'number' && typeof vb === 'number') return (va - vb) * direction
    return (
      String(va).localeCompare(String(vb), 'zh-CN', { numeric: true }) * direction
    )
  })
})

function toNumeric(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value.replace(/,/g, '').replace(/%$/, ''))
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

const numericColumns = computed<Set<string>>(() => {
  const result = new Set<string>()
  for (const column of props.columns) {
    const values = props.rows
      .map((row) => row[column])
      .filter((value) => value !== null && value !== undefined && value !== '')
    if (values.length > 0 && values.every((value) => toNumeric(value) !== null)) {
      result.add(column)
    }
  }
  return result
})

function isNumericColumn(column: string): boolean {
  return numericColumns.value.has(column)
}

const FINANCE_COLUMN_RE = /涨跌|环比|同比|收益|净流入/

function isFinanceColumn(column: string): boolean {
  return FINANCE_COLUMN_RE.test(column)
}

function cellColorClass(column: string, value: unknown): string {
  if (!showColorMode.value || !isFinanceColumn(column)) return 'text-slate-700'
  const numeric = toNumeric(value)
  if (numeric === null || numeric === 0) return 'text-slate-700'
  return numeric > 0 ? 'text-rose-600' : 'text-emerald-600'
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return '-'
  if (typeof value === 'number') {
    return value.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
  }
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

function escapeCsvCell(value: unknown): string {
  if (value === null || value === undefined) return ''
  const text = String(value)
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

function exportCsv(): void {
  if (!props.columns.length) return
  const lines = [props.columns.map(escapeCsvCell).join(',')]
  for (const row of sortedRows.value) {
    lines.push(props.columns.map((col) => escapeCsvCell(row[col])).join(','))
  }
  const blob = new Blob(['\ufeff' + lines.join('\r\n')], {
    type: 'text/csv;charset=utf-8;',
  })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = `query_result_${(props.traceId || 'result').slice(0, 8)}.csv`
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(url)
  showToast('已导出 Excel/CSV 文件（UTF-8 BOM）')
}

async function copyTsv(): Promise<void> {
  if (!props.columns.length) return
  const sanitize = (value: string): string => value.replace(/[\t\r\n]+/g, ' ')
  const lines = [props.columns.map((col) => sanitize(String(col))).join('\t')]
  for (const row of sortedRows.value) {
    lines.push(
      props.columns
        .map((col) => sanitize(formatCell(row[col])))
        .join('\t'),
    )
  }
  const text = lines.join('\n')
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const area = document.createElement('textarea')
      area.value = text
      document.body.appendChild(area)
      area.select()
      document.execCommand('copy')
      document.body.removeChild(area)
    }
    showToast('已复制表格（TSV）到剪贴板')
  } catch {
    showToast('复制失败，请手动选择复制', 'error')
  }
}
</script>

<template>
  <div>
    <div
      class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 bg-slate-50/60 px-4 py-2.5"
    >
      <div class="flex flex-wrap items-center gap-2 text-xs text-slate-500">
        <span class="inline-flex items-center gap-1">
          <Table2 class="h-3.5 w-3.5 text-slate-400" />
          共
          <span class="font-semibold tabular-nums text-slate-700">{{ props.rows.length }}</span>
          行 · 点击表头可排序
        </span>
        <span
          v-if="props.maskedColumns && props.maskedColumns.length"
          class="inline-flex items-center gap-1 text-[11px] text-amber-600"
        >
          <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <rect x="4" y="11" width="16" height="10" rx="2" />
            <path stroke-linecap="round" d="M8 11V7a4 4 0 018 0v4" />
          </svg>
          {{ props.maskedColumns.length }} 个敏感列已脱敏
        </span>
      </div>
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition"
          :class="
            showColorMode
              ? 'border-rose-200 bg-rose-50 text-rose-700 hover:bg-rose-100'
              : 'border-slate-200 bg-white text-slate-500 hover:text-slate-700'
          "
          :title="showColorMode ? '当前：红涨绿跌，点击关闭' : '当前：默认配色，点击开启红涨绿跌'"
          @click="showColorMode = !showColorMode"
        >
          红涨绿跌：{{ showColorMode ? '开' : '关' }}
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-blue-200 hover:text-blue-700"
          @click="copyTsv"
        >
          <Copy class="h-3.5 w-3.5" />
          复制表格（TSV）
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-blue-200 hover:text-blue-700"
          @click="exportCsv"
        >
          <Download class="h-3.5 w-3.5" />
          导出 Excel/CSV
        </button>
      </div>
    </div>

    <div class="custom-scrollbar max-h-[480px] overflow-auto">
      <table class="min-w-full border-separate border-spacing-0 text-sm">
        <thead>
          <tr>
            <th
              v-for="(col, colIdx) in props.columns"
              :key="col"
              class="cursor-pointer select-none whitespace-nowrap border-b border-slate-200 bg-slate-50 px-4 py-2.5 font-medium text-slate-600 hover:bg-slate-100"
              :class="[
                colIdx === 0 ? 'sticky left-0 top-0 z-30 shadow-[1px_0_0_#e2e8f0]' : 'sticky top-0 z-10',
                isNumericColumn(col) ? 'text-right' : 'text-left',
              ]"
              @click="toggleSort(col)"
            >
              <span
                class="inline-flex items-center gap-1"
                :class="isNumericColumn(col) ? 'justify-end' : ''"
              >
                {{ col }}
                <span
                  v-if="isMasked(col)"
                  class="inline-flex items-center text-amber-600"
                  title="敏感列：当前角色已脱敏显示"
                  aria-label="敏感列已脱敏"
                >
                  <svg class="h-3 w-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <rect x="4" y="11" width="16" height="10" rx="2" />
                    <path stroke-linecap="round" d="M8 11V7a4 4 0 018 0v4" />
                  </svg>
                </span>
                <span
                  class="text-[10px]"
                  :class="sortColumn === col ? 'text-blue-500' : 'text-slate-300'"
                >
                  {{ sortColumn === col ? (sortDir === 'asc' ? '▲' : '▼') : '↕' }}
                </span>
              </span>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(row, rowIdx) in sortedRows"
            :key="rowIdx"
            class="group hover:bg-sky-50/40"
          >
            <td
              v-for="(col, colIdx) in props.columns"
              :key="col"
              class="whitespace-nowrap border-b border-slate-100 px-4 py-2.5 tabular-nums"
              :class="[
                colIdx === 0
                  ? 'sticky left-0 z-10 bg-white shadow-[1px_0_0_#e2e8f0] group-hover:bg-sky-50'
                  : 'bg-transparent',
                isNumericColumn(col) ? 'text-right' : 'text-left',
                cellColorClass(col, row[col]),
              ]"
            >
              {{ formatCell(row[col]) }}
            </td>
          </tr>
          <tr v-if="sortedRows.length === 0">
            <td
              :colspan="props.columns.length || 1"
              class="px-4 py-8 text-center text-slate-400"
            >
              暂无数据
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
