<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts'
import type { ECharts, EChartsOption } from 'echarts'
import type { ChartSeries, ChartSpec } from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{
  spec?: ChartSpec | null
  columns: string[]
  rows: Record<string, unknown>[]
}>()

const chartContainer = ref<HTMLDivElement | null>(null)
const overrideType = ref<'line' | 'bar' | 'pie' | null>(null)
let chart: ECharts | null = null
let resizeObserver: ResizeObserver | null = null

const chartType = computed<string>(() => props.spec?.chart_type || 'table_only')
const effectiveType = computed<string>(() => overrideType.value || chartType.value)
const canRenderChart = computed(
  () =>
    Boolean(props.spec) &&
    chartType.value !== 'table_only' &&
    chartType.value !== 'kpi' &&
    props.rows.length > 0,
)
const isKpi = computed(() => chartType.value === 'kpi')

const switchOptions = computed<Array<{ key: 'line' | 'bar' | 'pie'; label: string }>>(() => [
  { key: 'line', label: '折线' },
  { key: 'bar', label: '柱状' },
  { key: 'pie', label: '饼图' },
])

function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null
  const num = Number(value)
  return Number.isFinite(num) ? num : null
}

function formatNumber(value: unknown): string {
  const num = toNumber(value)
  if (num === null) return value === null || value === undefined ? '-' : String(value)
  return num.toLocaleString('zh-CN', { maximumFractionDigits: 4 })
}

function seriesValueKey(series: ChartSeries, fallbackIndex = 1): string {
  return String(series.data_key || series.name || props.columns[fallbackIndex] || '')
}

function firstNumericColumn(): string {
  const candidate = props.columns.find((col) =>
    props.rows.some((row) => toNumber(row[col]) !== null),
  )
  return candidate || props.columns[props.columns.length - 1] || ''
}

function buildPieSeries(): Record<string, unknown> {
  const spec = props.spec
  const nameKey =
    spec?.x_axis || props.columns.find((col) => !props.rows.some((row) => toNumber(row[col]) !== null)) || props.columns[0] || ''
  const valueKey = spec?.series?.[0]
    ? seriesValueKey(spec.series[0], 1)
    : firstNumericColumn()
  return {
    type: 'pie',
    radius: ['38%', '68%'],
    center: ['50%', '52%'],
    avoidLabelOverlap: true,
    itemStyle: { borderRadius: 6, borderColor: '#fff', borderWidth: 2 },
    label: { formatter: '{b}: {d}%' },
    data: props.rows.map((row) => ({
      name: String(row[nameKey] ?? '-'),
      value: toNumber(row[valueKey]) ?? 0,
    })),
  }
}

function buildOption(): Record<string, unknown> {
  const spec = props.spec
  if (!spec) return {}
  const type = effectiveType.value
  const base = {
    backgroundColor: 'transparent',
    tooltip: { trigger: type === 'pie' ? 'item' : 'axis' },
    animationDuration: 350,
  }
  if (type === 'pie') {
    return {
      ...base,
      legend: { type: 'scroll', bottom: 0, textStyle: { color: '#475569' } },
      series: [buildPieSeries()],
    }
  }

  const xKey = spec.x_axis || props.columns[0] || ''
  const categories = props.rows.map((row, index) =>
    xKey && row[xKey] !== undefined && row[xKey] !== null
      ? String(row[xKey])
      : String(index + 1),
  )
  const rawSeries = spec.series?.length
    ? spec.series
    : [{ name: firstNumericColumn(), data_key: firstNumericColumn(), y_axis_index: 0 }]
  const series = rawSeries.map((item) => {
    const seriesType =
      type === 'line' ? 'line' : type === 'bar' ? 'bar' : item.type === 'line' ? 'line' : 'bar'
    return {
      name: item.name || seriesValueKey(item),
      type: seriesType,
      yAxisIndex: typeof item.y_axis_index === 'number' ? item.y_axis_index : 0,
      smooth: seriesType === 'line',
      symbolSize: 7,
      barMaxWidth: 38,
      itemStyle:
        seriesType === 'bar'
          ? { borderRadius: [5, 5, 0, 0] }
          : { lineStyle: { width: 2.5 } },
      data: props.rows.map((row) => toNumber(row[seriesValueKey(item)])),
    }
  })
  const maxAxisIndex = Math.max(
    0,
    ...series.map((item) => Number(item.yAxisIndex || 0)),
  )
  const axisCount = Math.max(1, maxAxisIndex + 1, spec.y_axes?.length || 1)
  const yAxes: Record<string, unknown>[] = []
  for (let index = 0; index < axisCount; index += 1) {
    const meta = spec.y_axes?.[index] || {}
    yAxes.push({
      type: 'value',
      name: meta.name || (index === 0 ? '数值' : '辅助轴'),
      position: meta.position || (index === 0 ? 'left' : 'right'),
      axisLabel: { color: '#64748b' },
      nameTextStyle: { color: '#64748b' },
      splitLine: index === 0 ? { lineStyle: { color: '#e2e8f0', type: 'dashed' } } : { show: false },
    })
  }
  return {
    ...base,
    color: ['#2563eb', '#7c3aed', '#f59e0b', '#10b981', '#ef4444', '#06b6d4'],
    legend: { top: 0, textStyle: { color: '#475569' } },
    grid: { left: 18, right: axisCount > 1 ? 28 : 18, top: 42, bottom: 28, containLabel: true },
    xAxis: {
      type: 'category',
      boundaryGap: type !== 'line',
      data: categories,
      axisLabel: { color: '#64748b', hideOverlap: true },
      axisLine: { lineStyle: { color: '#cbd5e1' } },
    },
    yAxis: yAxes,
    series,
  }
}

async function renderChart(): Promise<void> {
  await nextTick()
  if (!canRenderChart.value || !chartContainer.value) return
  if (!chart) {
    chart = echarts.init(chartContainer.value)
  }
  chart.setOption(buildOption() as EChartsOption, true)
  chart.resize()
}

function disposeChart(): void {
  if (chart) {
    chart.dispose()
    chart = null
  }
}

function switchChartType(type: 'line' | 'bar' | 'pie'): void {
  overrideType.value = type
  void renderChart()
}

function exportPng(): void {
  if (!props.spec || props.spec.chart_type === 'table_only') return
  if (!chart) {
    showToast('KPI 指标卡暂不支持图表导出', 'error')
    return
  }
  try {
    const url = chart.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#ffffff' })
    const link = document.createElement('a')
    link.href = url
    link.download = `chatbi_chart_${Date.now()}.png`
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    showToast('图表 PNG 已导出')
  } catch {
    showToast('导出图表失败', 'error')
  }
}

function handleWindowResize(): void {
  chart?.resize()
}

onMounted(() => {
  void renderChart()
  if (chartContainer.value && typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => chart?.resize())
    resizeObserver.observe(chartContainer.value)
  }
  window.addEventListener('resize', handleWindowResize)
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  window.removeEventListener('resize', handleWindowResize)
  disposeChart()
})

watch(
  () => [props.spec, props.columns, props.rows],
  () => {
    overrideType.value = null
    if (props.spec?.chart_type === 'kpi' || props.spec?.chart_type === 'table_only') {
      disposeChart()
    }
    void renderChart()
  },
  { deep: true },
)

watch(chartType, () => {
  overrideType.value = null
  void renderChart()
})
</script>

<template>
  <div v-if="props.spec && props.spec.chart_type !== 'table_only'" class="bg-white">
    <div
      class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 bg-gradient-to-r from-slate-50 to-blue-50/40 px-4 py-2.5"
    >
      <div class="min-w-0">
        <div class="truncate text-sm font-semibold text-slate-800">
          {{ props.spec.title || '智能图表' }}
        </div>
        <div class="mt-0.5 truncate text-[11px] text-slate-400">
          {{ props.spec.reason }}
        </div>
      </div>
      <div class="flex items-center gap-1.5">
        <template v-if="!isKpi">
          <button
            v-for="item in switchOptions"
            :key="item.key"
            class="rounded-lg border px-2 py-1 text-[11px] font-medium transition"
            :class="
              effectiveType === item.key
                ? 'border-blue-300 bg-blue-600 text-white'
                : 'border-slate-200 bg-white text-slate-600 hover:border-blue-300 hover:text-blue-700'
            "
            @click="switchChartType(item.key)"
          >
            {{ item.label }}
          </button>
        </template>
        <button
          class="rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
          @click="exportPng"
        >
          导出 PNG
        </button>
      </div>
    </div>

    <template v-if="isKpi">
      <div class="grid grid-cols-1 gap-3 p-4 sm:grid-cols-2 lg:grid-cols-4">
        <div
          v-for="(series, idx) in props.spec.series"
          :key="idx"
          class="rounded-xl border border-blue-100 bg-gradient-to-br from-white to-blue-50/60 p-4"
        >
          <div class="text-xs font-medium text-slate-500">
            {{ series.name || series.data_key }}
          </div>
          <div class="mt-2 truncate text-2xl font-bold tabular-nums text-slate-900">
            {{ formatNumber(props.rows[0]?.[seriesValueKey(series)]) }}
          </div>
        </div>
      </div>
    </template>
    <div
      v-else-if="canRenderChart"
      ref="chartContainer"
      class="h-80 w-full px-2 py-2"
    ></div>
    <div v-else class="px-4 py-10 text-center text-xs text-slate-400">
      当前结果暂无可用图表数据，请切换表格视图查看明细。
    </div>
  </div>
</template>
