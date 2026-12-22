<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  Lock,
  ShieldCheck,
  Sparkles,
} from 'lucide-vue-next'
import { showToast } from '@/composables/useToast'

const PREF_KEY = 'chatbi:summary-card-enabled'

const props = withDefaults(
  defineProps<{
    loading?: boolean
    streaming?: boolean
    sentences?: string[]
    summaryText?: string
    fallbackText?: string
    rlsScopeText?: string
    aggregationScope?: string
    totalRows?: number | null
    displayedRows?: number | null
    isTruncated?: boolean
    summaryMode?: string
    verified?: boolean
    latencyMs?: number | null
  }>(),
  {
    loading: false,
    streaming: false,
    sentences: () => [],
    summaryText: '',
    fallbackText: '',
    rlsScopeText: '',
    aggregationScope: '',
    totalRows: null,
    displayedRows: null,
    isTruncated: false,
    summaryMode: '',
    verified: false,
    latencyMs: null,
  },
)

const autoEnabled = ref(true)
const collapsed = ref(false)
const copied = ref(false)

onMounted(() => {
  try {
    const raw = window.localStorage.getItem(PREF_KEY)
    if (raw === '0' || raw === 'false') autoEnabled.value = false
  } catch {
    autoEnabled.value = true
  }
})

watch(autoEnabled, (value) => {
  try {
    window.localStorage.setItem(PREF_KEY, value ? '1' : '0')
  } catch {
    // localStorage 不可用时仅保持当前会话偏好
  }
})

const normalizedMode = computed(() => String(props.summaryMode || '').trim().toUpperCase())
const normalizedScope = computed(() => String(props.aggregationScope || '').trim().toUpperCase())

const isSkipped = computed(() => normalizedMode.value === 'SKIPPED')
const isLoading = computed(() => props.loading && !isSkipped.value)
const isStreaming = computed(() => props.streaming && !isSkipped.value)

const renderedSentences = computed(() => {
  const list = (props.sentences || []).map((item) => String(item || '')).filter(Boolean)
  if (list.length) return list
  return []
})

const resolvedText = computed(() => {
  const fromText = String(props.summaryText || '').trim()
  if (fromText) return fromText
  const fromSentences = renderedSentences.value.join('')
  if (fromSentences.trim()) return fromSentences.trim()
  return String(props.fallbackText || '').trim()
})

const showSkeleton = computed(
  () => autoEnabled.value && !collapsed.value && isLoading.value && !resolvedText.value,
)

const rlsDisplay = computed(() => String(props.rlsScopeText || '').trim())

const scopeBadge = computed<{ label: string; tone: 'emerald' | 'amber' } | null>(() => {
  const format = (value: number | null) =>
    value === null || value === undefined ? '' : Number(value).toLocaleString('zh-CN')
  const totalText = format(props.totalRows)
  const displayedValue = props.displayedRows ?? props.totalRows
  const displayedText = format(displayedValue)
  if (
    normalizedScope.value === 'SAMPLE_TOP_N' ||
    (props.isTruncated &&
      normalizedScope.value !== 'FULL_COMPANION_AGG' &&
      normalizedScope.value !== 'FULL_MEMORY')
  ) {
    return {
      label: `仅基于前 ${displayedText || 'N'} 条样本`,
      tone: 'amber',
    }
  }
  if (normalizedScope.value === 'FULL_COMPANION_AGG') {
    return {
      label: totalText ? `全量 ${totalText} 条精确汇总` : '全量精确汇总',
      tone: 'emerald',
    }
  }
  if (normalizedScope.value === 'FULL_MEMORY') {
    return {
      label: totalText ? `全量 ${totalText} 条结果` : '全量结果',
      tone: 'emerald',
    }
  }
  if (props.isTruncated) {
    return {
      label: `仅基于前 ${displayedText || 'N'} 条样本`,
      tone: 'amber',
    }
  }
  return null
})

const verificationBadge = computed<{ label: string; tone: 'emerald' | 'amber' } | null>(() => {
  if (normalizedMode.value === 'LLM_VERIFIED') {
    return { label: '数值已核验 ✓', tone: 'emerald' }
  }
  if (normalizedMode.value === 'TEMPLATE_FALLBACK') {
    return { label: '确定性模板摘要', tone: 'amber' }
  }
  return null
})

const showHeader = computed(
  () => Boolean(rlsDisplay.value || scopeBadge.value || verificationBadge.value || resolvedText.value || isLoading.value),
)

function toggleAutoSummary(): void {
  autoEnabled.value = !autoEnabled.value
  if (autoEnabled.value) collapsed.value = false
}

function toggleCollapsed(): void {
  collapsed.value = !collapsed.value
}

function fallbackCopy(text: string): boolean {
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(area)
    return ok
  } catch {
    return false
  }
}

function copySummary(): void {
  const text = resolvedText.value
  if (!text) return
  const markCopied = (): void => {
    copied.value = true
    showToast('总结文本已复制')
    window.setTimeout(() => {
      copied.value = false
    }, 1600)
  }
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(markCopied, () => {
      if (fallbackCopy(text)) markCopied()
      else showToast('复制失败，请手动复制', 'error')
    })
    return
  }
  if (fallbackCopy(text)) markCopied()
  else showToast('复制失败，请手动复制', 'error')
}
</script>

<template>
  <div class="fade-in overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
    <div
      v-if="isSkipped"
      class="flex items-center gap-2 bg-slate-50/80 px-4 py-2.5 text-xs text-slate-500"
    >
      <Sparkles class="h-3.5 w-3.5 text-slate-400" />
      <span class="font-medium text-slate-600">AI 数据解读</span>
      <span class="text-slate-400">已跳过自动总结（空结果或单值标量指标，无需调用大模型）</span>
    </div>

    <template v-else-if="showHeader">
      <div class="border-b border-slate-100 bg-gradient-to-r from-sky-50/90 via-blue-50/60 to-white px-4 py-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2 text-xs font-semibold text-blue-700">
            <Sparkles class="h-3.5 w-3.5" />
            <span>AI 数据解读</span>
            <span
              v-if="isLoading || isStreaming"
              class="rounded-full bg-blue-100/80 px-2 py-0.5 text-[10px] font-medium text-blue-600"
            >
              {{ isLoading ? '正在生成…' : '流式播报中…' }}
            </span>
          </div>
          <div class="flex items-center gap-1.5">
            <button
              type="button"
              role="switch"
              :aria-checked="autoEnabled"
              class="inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] font-medium transition"
              :class="
                autoEnabled
                  ? 'border-blue-200 bg-blue-50 text-blue-700 hover:bg-blue-100'
                  : 'border-slate-200 bg-white text-slate-500 hover:bg-slate-50'
              "
              :title="autoEnabled ? '关闭自动总结' : '开启自动总结'"
              @click="toggleAutoSummary"
            >
              <span
                class="inline-block h-2.5 w-2.5 rounded-full"
                :class="autoEnabled ? 'bg-blue-500' : 'bg-slate-300'"
              />
              自动总结
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
              :title="collapsed ? '展开总结' : '折叠总结'"
              @click="toggleCollapsed"
            >
              <ChevronDown v-if="collapsed" class="h-3.5 w-3.5" />
              <ChevronUp v-else class="h-3.5 w-3.5" />
              {{ collapsed ? '展开' : '折叠' }}
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700 disabled:cursor-not-allowed disabled:opacity-40"
              :disabled="!resolvedText"
              title="复制总结文本"
              @click="copySummary"
            >
              <Copy class="h-3.5 w-3.5" />
              {{ copied ? '已复制' : '复制' }}
            </button>
          </div>
        </div>

        <div
          v-if="rlsDisplay"
          class="mt-2 flex items-start gap-2 rounded-xl border border-slate-200/90 bg-white/80 px-3 py-2 text-xs text-slate-600"
        >
          <Lock class="mt-0.5 h-3.5 w-3.5 shrink-0 text-slate-400" />
          <span class="shrink-0 font-semibold text-slate-600">权限口径</span>
          <span class="min-w-0 break-words leading-relaxed text-slate-700">{{ rlsDisplay }}</span>
        </div>

        <div class="mt-2 flex flex-wrap items-center gap-1.5">
          <span
            v-if="scopeBadge"
            class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold"
            :class="
              scopeBadge.tone === 'emerald'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-amber-200 bg-amber-50 text-amber-700'
            "
          >
            <ShieldCheck class="h-3 w-3" />
            {{ scopeBadge.label }}
          </span>
          <span
            v-if="verificationBadge"
            class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold"
            :class="
              verificationBadge.tone === 'emerald'
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-amber-200 bg-amber-50 text-amber-700'
            "
          >
            <CheckCircle2 v-if="verificationBadge.tone === 'emerald'" class="h-3 w-3" />
            <AlertTriangle v-else class="h-3 w-3" />
            {{ verificationBadge.label }}
          </span>
          <span
            v-if="latencyMs !== null && latencyMs !== undefined && latencyMs > 0"
            class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-500"
          >
            <Clock class="h-3 w-3" />
            {{ latencyMs }}ms
          </span>
        </div>
      </div>

      <div v-if="!collapsed" class="px-4 py-3">
        <div
          v-if="!autoEnabled"
          class="rounded-xl border border-dashed border-slate-200 bg-slate-50/70 px-3 py-2 text-xs text-slate-500"
        >
          已关闭自动总结，结果表格与口径信息不受影响；可在右上角重新开启。
        </div>
        <template v-else>
          <div v-if="showSkeleton" class="space-y-2.5 py-1" aria-label="正在生成 AI 数据解读">
            <div class="summary-skeleton-line w-11/12" />
            <div class="summary-skeleton-line w-4/5" />
            <div class="summary-skeleton-line w-2/3" />
          </div>
          <div
            v-else-if="renderedSentences.length"
            class="whitespace-pre-wrap text-sm leading-relaxed text-slate-700"
          >
            <span
              v-for="(sentence, index) in renderedSentences"
              :key="`${index}-${sentence.slice(0, 8)}`"
              class="sentence-in"
            >{{ sentence }}</span>
            <span v-if="isStreaming" class="typing-caret" />
          </div>
          <div
            v-else-if="resolvedText"
            class="whitespace-pre-wrap text-sm leading-relaxed text-slate-700"
          >
            {{ resolvedText }}
            <span v-if="isStreaming" class="typing-caret" />
          </div>
          <div v-else-if="isLoading || isStreaming" class="text-xs text-slate-400">
            正在等待受控流式总结…
          </div>
          <div v-else class="text-xs text-slate-400">暂无解读内容</div>
        </template>
      </div>
    </template>
  </div>
</template>

<style scoped>
.summary-skeleton-line {
  height: 12px;
  border-radius: 9999px;
  background: linear-gradient(90deg, #e0f2fe 25%, #f0f9ff 37%, #dbeafe 63%);
  background-size: 400% 100%;
  animation: summaryShimmer 1.4s ease infinite;
}

@keyframes summaryShimmer {
  0% {
    background-position: 100% 50%;
  }
  100% {
    background-position: 0 50%;
  }
}

.sentence-in {
  animation: sentenceFade 0.28s ease-out both;
}

@keyframes sentenceFade {
  from {
    opacity: 0;
    transform: translateY(2px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
</style>
