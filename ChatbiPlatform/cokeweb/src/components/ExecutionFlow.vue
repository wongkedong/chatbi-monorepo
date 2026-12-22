<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { Check, ChevronDown, Code2, EyeOff, ListTree, Search, Zap } from 'lucide-vue-next'
import type { ExecutionStep, RecallTraceField, RecallTracePayload } from '@/api/types'

const props = withDefaults(
  defineProps<{
    steps: ExecutionStep[]
    totalLatencyMs?: number | null
    finished?: boolean
    question?: string | null
    recallTrace?: RecallTracePayload | null
    debugSql?: string | null
    dsl?: Record<string, unknown> | null
    maskedColumns?: string[]
    joinStrategy?: string | null
  }>(),
  {
    totalLatencyMs: null,
    finished: false,
    question: null,
    recallTrace: null,
    debugSql: '',
    dsl: null,
    maskedColumns: () => [],
    joinStrategy: null,
  },
)

type ExecutionTab = 'recall' | 'steps' | 'sql'

const expanded = ref(false)
const activeTab = ref<ExecutionTab>('recall')
const noiseExpanded = ref(false)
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

const runningStep = computed(
  () => props.steps.find((step) => step.status === 'running') || props.steps[completedCount.value] || null,
)

const trace = computed<RecallTracePayload | null>(
  () => props.recallTrace || props.steps.find((step) => step.recall_trace)?.recall_trace || null,
)
const entities = computed(() => trace.value?.entities || [])
const fieldGroups = computed(() => trace.value?.field_groups || [])
const fields = computed(() => trace.value?.fields || [])
const valueGroundings = computed(() => trace.value?.value_groundings || [])
const businessRules = computed(() => trace.value?.business_rules || [])
const filteredNoise = computed(
  () => trace.value?.filtered_noise || { count: 0, samples: [] },
)

const CHANNEL_LABELS: Record<string, string> = {
  BM25_EXACT: 'BM25 精确',
  VECTOR_RERANK: '向量重排',
  GROUP_EXPANSION: '分组扩展',
  VALUE_GROUNDING: '值锚定',
  GRAPH_COMPLETION: '拓扑补全',
  BUSINESS_RULE: '业务规则',
}

const CHANNEL_CLASSES: Record<string, string> = {
  BM25_EXACT: 'border-blue-200 bg-blue-50 text-blue-700',
  VECTOR_RERANK: 'border-violet-200 bg-violet-50 text-violet-700',
  GROUP_EXPANSION: 'border-teal-200 bg-teal-50 text-teal-700',
  VALUE_GROUNDING: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  GRAPH_COMPLETION: 'border-sky-200 bg-sky-50 text-sky-700',
  BUSINESS_RULE: 'border-amber-200 bg-amber-50 text-amber-700',
}

function channelLabel(channel?: string): string {
  return CHANNEL_LABELS[String(channel || '')] || String(channel || '未知通道')
}

function channelClass(channel?: string): string {
  return CHANNEL_CLASSES[String(channel || '')] || 'border-slate-200 bg-slate-50 text-slate-600'
}

const ROLE_LABELS: Record<string, string> = {
  METRIC: '指标',
  DIMENSION: '维度',
  TIME: '时间',
  FORMULA: '公式',
}

function roleLabel(role?: string): string {
  return ROLE_LABELS[String(role || '')] || String(role || '字段')
}

function fieldScore(field: RecallTraceField): string {
  const score = Number(field.score)
  return Number.isFinite(score) ? score.toFixed(2) : '0.00'
}

const joinStrategyLabel = computed(() => {
  const strategy = String(props.joinStrategy || '').trim().toUpperCase()
  if (strategy === 'SMART_0_JOIN') return '智能 0-JOIN'
  if (strategy === 'ANCHOR_JOIN') return '跨表锚定关联'
  if (strategy === 'MULTI_ENTITY_JOIN') return '多实体安全关联'
  return ''
})

const collapsedSummary = computed(() => {
  const parts = [`耗时 ${formatSeconds(totalLatency.value)}`]
  if (trace.value) {
    parts.push(`召回 ${fields.value.length} 字段 / ${businessRules.value.length} 规则`)
  } else {
    const desc = allCompleted.value
      ? `${props.steps.length} 步安全校验通过`
      : `已完成 ${completedCount.value}/${props.steps.length} 步`
    parts.push(desc)
  }
  if (joinStrategyLabel.value) parts.push(joinStrategyLabel.value)
  return parts.join(' · ')
})

function formatJson(value: unknown): string {
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
</script>

<template>
  <div v-if="steps.length" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
    <!-- 运行中兜底单行进度 -->
    <div v-if="!finished || isRunning" class="flex items-center gap-2 px-3 py-2">
      <span class="relative flex h-3.5 w-3.5 shrink-0 items-center justify-center">
        <span class="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-60" />
        <span class="relative inline-flex h-2 w-2 rounded-full bg-blue-600" />
      </span>
      <span class="truncate text-xs font-medium text-slate-700">
        {{ runningStep?.title || '正在执行安全校验流程' }}
      </span>
      <span class="ml-auto shrink-0 font-mono text-[11px] tabular-nums text-slate-400">
        {{ completedCount }}/{{ steps.length }} · {{ formatSeconds(totalLatency) }}
      </span>
    </div>

    <!-- 展开：召回白盒 / 执行步骤 / SQL 白盒 -->
    <div v-else-if="expanded" class="p-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-medium text-slate-700">
          <Zap class="h-3.5 w-3.5 text-blue-600" />
          执行轨迹与召回详情
          <span class="font-mono text-[11px] font-normal text-slate-400">
            总耗时 {{ formatSeconds(totalLatency) }}
          </span>
        </div>
        <button
          type="button"
          class="rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-500 transition hover:text-slate-800"
          @click="expanded = false"
        >
          收起
        </button>
      </div>

      <div class="mt-2.5 inline-flex max-w-full flex-wrap rounded-lg bg-slate-100 p-0.5 text-[11px]">
        <button
          type="button"
          class="rounded-md px-2.5 py-1 font-medium transition"
          :class="activeTab === 'recall' ? 'bg-white text-blue-700 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
          @click="activeTab = 'recall'"
        >
          召回详情（为什么选这些字段）
        </button>
        <button
          type="button"
          class="rounded-md px-2.5 py-1 font-medium transition"
          :class="activeTab === 'steps' ? 'bg-white text-blue-700 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
          @click="activeTab = 'steps'"
        >
          执行步骤与耗时
        </button>
        <button
          type="button"
          class="rounded-md px-2.5 py-1 font-medium transition"
          :class="activeTab === 'sql' ? 'bg-white text-blue-700 shadow-sm' : 'text-slate-500 hover:text-slate-800'"
          @click="activeTab = 'sql'"
        >
          SQL 与技术白盒
        </button>
      </div>

      <!-- Tab 1：召回详情 -->
      <div v-if="activeTab === 'recall'" class="mt-3 space-y-2.5">
        <div v-if="!trace" class="rounded-xl border border-slate-200 bg-slate-50/70 px-3 py-2.5 text-xs text-slate-500">
          当前历史消息未携带召回白盒轨迹，仅展示执行步骤。
        </div>
        <template v-else>
          <section class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
            <div class="flex items-center gap-1.5 text-xs font-semibold text-slate-700">
              <ListTree class="h-3.5 w-3.5 text-blue-600" />
              业务实体与分组
            </div>
            <div class="mt-2 grid grid-cols-1 gap-2 lg:grid-cols-2">
              <div
                v-for="(entity, idx) in entities"
                :key="`entity-${entity.entity_id || idx}`"
                class="rounded-lg border border-blue-100 bg-white px-2.5 py-2"
              >
                <div class="text-xs font-semibold text-slate-800">
                  {{ entity.entity_name || entity.entity_id || '未命名实体' }}
                  <span class="ml-1 font-mono text-[10px] font-normal text-slate-400">
                    {{ entity.entity_id }}
                  </span>
                </div>
                <div class="mt-0.5 text-[11px] leading-relaxed text-slate-500">{{ entity.reason }}</div>
              </div>
              <div
                v-for="(group, idx) in fieldGroups"
                :key="`group-${group.group_id || idx}`"
                class="rounded-lg border border-teal-100 bg-white px-2.5 py-2"
              >
                <div class="flex flex-wrap items-center gap-1.5 text-xs font-semibold text-slate-800">
                  <span>{{ group.group_name || group.group_id || '未命名分组' }}</span>
                  <span v-if="group.entity_name" class="rounded-full border border-teal-200 bg-teal-50 px-1.5 py-0.5 text-[10px] font-medium text-teal-700">
                    {{ group.entity_name }}
                  </span>
                </div>
                <div class="mt-0.5 text-[11px] leading-relaxed text-slate-500">{{ group.reason }}</div>
              </div>
            </div>
            <div v-if="!entities.length && !fieldGroups.length" class="mt-1.5 text-[11px] text-slate-400">
              本次召回未命中实体分组。
            </div>
          </section>

          <section class="rounded-xl border border-slate-200 bg-white p-3">
            <div class="flex flex-wrap items-center gap-1.5 text-xs font-semibold text-slate-700">
              <Search class="h-3.5 w-3.5 text-blue-600" />
              召回语义字段
              <span class="text-[11px] font-normal text-slate-400">共 {{ fields.length }} 个字段</span>
            </div>
            <div class="mt-2 overflow-x-auto">
              <table class="w-full min-w-[640px] border-separate border-spacing-0 text-left text-[11px]">
                <thead>
                  <tr class="text-slate-400">
                    <th class="border-b border-slate-100 pb-1.5 pr-2 font-medium">字段名</th>
                    <th class="border-b border-slate-100 pb-1.5 pr-2 font-medium">所属实体 / 分组</th>
                    <th class="border-b border-slate-100 pb-1.5 pr-2 font-medium">召回通道</th>
                    <th class="border-b border-slate-100 pb-1.5 pr-2 font-medium">确定性召回理由</th>
                    <th class="border-b border-slate-100 pb-1.5 text-right font-medium">得分</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(field, idx) in fields" :key="`${field.pool_id || 'field'}-${idx}`">
                    <td class="border-b border-slate-50 py-2 pr-2 align-top">
                      <div class="font-semibold text-slate-800">{{ field.field_name || field.pool_id }}</div>
                      <div class="mt-0.5 flex flex-wrap items-center gap-1 font-mono text-[10px] text-slate-400">
                        <span>{{ field.pool_id }}</span>
                        <span class="rounded border border-slate-200 bg-slate-50 px-1 py-0.5 font-sans">
                          {{ roleLabel(field.field_role) }}
                        </span>
                      </div>
                    </td>
                    <td class="border-b border-slate-50 py-2 pr-2 align-top text-slate-600">
                      <div>{{ field.entity_name || '—' }}</div>
                      <div class="mt-0.5 text-[10px] text-slate-400">{{ field.group_name || '未分组' }}</div>
                    </td>
                    <td class="border-b border-slate-50 py-2 pr-2 align-top">
                      <span class="inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold" :class="channelClass(field.source_channel)">
                        {{ channelLabel(field.source_channel) }}
                      </span>
                    </td>
                    <td class="border-b border-slate-50 py-2 pr-2 align-top leading-relaxed text-slate-600">
                      {{ field.reason }}
                    </td>
                    <td class="border-b border-slate-50 py-2 text-right align-top font-mono tabular-nums text-slate-500">
                      {{ fieldScore(field) }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="!fields.length" class="mt-2 text-[11px] text-slate-400">未召回语义字段。</div>
          </section>

          <section class="rounded-xl border border-emerald-200 bg-emerald-50/40 p-3">
            <div class="text-xs font-semibold text-emerald-900">字典与主数据值锚定</div>
            <div v-if="valueGroundings.length" class="mt-2 space-y-1.5">
              <div
                v-for="(item, idx) in valueGroundings"
                :key="`grounding-${idx}`"
                class="flex flex-wrap items-center gap-1.5 rounded-lg border border-emerald-100 bg-white px-2.5 py-1.5 text-[11px]"
              >
                <span class="rounded-full border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 font-semibold text-emerald-700">
                  {{ item.source === 'MASTER_VALUE' ? '主数据' : '标准字典' }}
                </span>
                <span class="text-slate-700">「{{ item.raw_text }}」 → <span class="font-medium">{{ item.matched_value }}</span></span>
                <span class="text-slate-400">字段：{{ item.field_name }}</span>
                <span class="text-slate-500">{{ item.reason }}</span>
              </div>
            </div>
            <div v-else class="mt-1.5 text-[11px] text-emerald-700/70">本次问题未触发字典或主数据值锚定。</div>
          </section>

          <section class="rounded-xl border border-amber-200 bg-amber-50/40 p-3">
            <div class="text-xs font-semibold text-amber-900">触发的业务口径规则</div>
            <div v-if="businessRules.length" class="mt-2 space-y-1.5">
              <div
                v-for="(rule, idx) in businessRules"
                :key="`rule-${rule.rule_id || idx}`"
                class="flex flex-wrap items-center gap-1.5 rounded-lg border border-amber-100 bg-white px-2.5 py-1.5 text-[11px]"
              >
                <span class="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 font-semibold text-amber-700">
                  {{ rule.rule_type || '规则' }}
                </span>
                <span class="font-medium text-slate-800">{{ rule.rule_name || rule.rule_id }}</span>
                <span class="text-slate-500">{{ rule.reason }}</span>
              </div>
            </div>
            <div v-else class="mt-1.5 text-[11px] text-amber-700/70">本次问题未触发额外业务口径规则。</div>
          </section>

          <div class="rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2 text-[11px] text-slate-500">
            <button
              type="button"
              class="flex w-full items-center justify-between gap-2 text-left transition hover:text-slate-700"
              @click="noiseExpanded = !noiseExpanded"
            >
              <span class="inline-flex items-center gap-1.5">
                <EyeOff class="h-3.5 w-3.5 text-slate-400" />
                已自动屏蔽 {{ filteredNoise.count || 0 }} 个仅关联外键 / 技术噪声列
              </span>
              <ChevronDown
                class="h-3.5 w-3.5 text-slate-400 transition-transform"
                :class="noiseExpanded ? 'rotate-180' : ''"
              />
            </button>
            <ul v-if="noiseExpanded" class="mt-1.5 space-y-1 rounded-lg bg-white px-2.5 py-1.5 font-mono text-[10px] text-slate-500">
              <li v-for="(sample, idx) in filteredNoise.samples || []" :key="`noise-${idx}`">
                {{ sample }}
              </li>
              <li v-if="!(filteredNoise.samples || []).length">暂无噪声列样例</li>
            </ul>
          </div>
        </template>
      </div>

      <!-- Tab 2：执行步骤与耗时 -->
      <div v-else-if="activeTab === 'steps'" class="mt-3 space-y-2">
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

      <!-- Tab 3：SQL 与技术白盒 -->
      <div v-else class="mt-3 space-y-2.5">
        <div
          v-if="maskedColumns.length"
          class="flex flex-wrap items-center gap-1.5 rounded-xl border border-amber-200 bg-amber-50/50 px-3 py-2 text-[11px] text-amber-800"
        >
          <span class="font-semibold">已脱敏列</span>
          <span
            v-for="column in maskedColumns"
            :key="column"
            class="rounded-md border border-amber-200 bg-white px-1.5 py-0.5"
          >
            {{ column }}
          </span>
        </div>
        <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div class="min-w-0">
            <div class="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
              <Code2 class="h-3.5 w-3.5 text-slate-400" />
              Compiled SQL
            </div>
            <pre class="custom-scrollbar max-h-80 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100">{{ debugSql || '暂无 SQL' }}</pre>
          </div>
          <div class="min-w-0">
            <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-500">
              JSON DSL
            </div>
            <pre class="custom-scrollbar max-h-80 overflow-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-emerald-200">{{ formatJson(dsl) || '暂无 DSL' }}</pre>
          </div>
        </div>
      </div>
    </div>

    <!-- 完成后默认收纳为单行状态条 -->
    <button
      v-else
      type="button"
      class="flex w-full items-center justify-between gap-2 bg-slate-50/70 px-3 py-2 text-left text-xs text-slate-500 transition hover:bg-slate-50"
      @click="expanded = true"
    >
      <span class="flex min-w-0 items-center gap-2">
        <Zap class="h-3.5 w-3.5 shrink-0 text-blue-500" />
        <span class="truncate">
          <span class="font-medium text-slate-600">{{ collapsedSummary }}</span>
        </span>
      </span>
      <span class="inline-flex shrink-0 items-center gap-1 text-[11px] text-slate-400">
        查看召回与执行轨迹
        <ChevronDown class="h-3.5 w-3.5" />
      </span>
    </button>
  </div>
</template>
