<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { GitBranch, Search, Sparkles } from 'lucide-vue-next'
import { api } from '@/api/client'
import type {
  RagDebugRecallResponse,
  RagMatchedFieldGroup,
  RagVersionOut,
  TriggeredBusinessRule,
  ValueGroundingResult,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

type Hit = Record<string, unknown>

const props = withDefaults(
  defineProps<{
    versions?: RagVersionOut[]
  }>(),
  {
    versions: () => [],
  },
)

const localVersions = ref<RagVersionOut[]>([])
const versions = computed<RagVersionOut[]>(() =>
  props.versions && props.versions.length ? props.versions : localVersions.value,
)

const question = ref('哪只产品最抗跌')
const selectedIndex = ref('')
const topK = ref(15)
const loading = ref(false)
const errorText = ref('')
const result = ref<RagDebugRecallResponse | null>(null)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function loadVersionsIfNeeded(): Promise<void> {
  if (props.versions && props.versions.length) return
  try {
    localVersions.value = await api.listRagVersions()
  } catch (error) {
    showToast(`加载索引版本失败：${errorMessage(error)}`, 'error')
  }
}

function defaultIndexName(): string {
  const items = versions.value
  const active = items.find((item) => item.is_active)
  if (active?.es_index_name) return active.es_index_name
  const best = items.find((item) => item.is_best)
  if (best?.es_index_name) return best.es_index_name
  const ready = items.find((item) => item.status === 'READY')
  return ready?.es_index_name || ''
}

watch(
  () => versions.value.map((item) => `${item.version_id}:${item.es_index_name}`).join('|'),
  () => {
    if (
      !selectedIndex.value ||
      !versions.value.some((item) => item.es_index_name === selectedIndex.value)
    ) {
      selectedIndex.value = defaultIndexName()
    }
  },
  { immediate: true },
)

async function simulateRecall(): Promise<void> {
  if (loading.value) return
  const q = question.value.trim()
  if (!q) {
    showToast('请输入待调试的业务问句', 'error')
    return
  }
  loading.value = true
  errorText.value = ''
  try {
    result.value = await api.debugRagRecall({
      question: q,
      es_index_name: selectedIndex.value || undefined,
      top_k: topK.value,
    })
  } catch (error) {
    result.value = null
    errorText.value = errorMessage(error)
    showToast(`模拟召回失败：${errorText.value}`, 'error')
  } finally {
    loading.value = false
  }
}

function toNumber(value: unknown, fallback = 0): number {
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : fallback
}

function text(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

function hitId(hit: Hit): string {
  return text(hit.pool_id) || text(hit.field_name) || '-'
}

function hitName(hit: Hit): string {
  return (
    text(hit.pool_name) ||
    text(hit.field_name) ||
    text(hit.pool_id) ||
    '未命名字段'
  )
}

function hitScore(hit: Hit, keys: string[]): number {
  for (const key of keys) {
    if (hit[key] !== undefined && hit[key] !== null) return toNumber(hit[key])
  }
  return 0
}

function optionalScore(hit: Hit, key: string): string {
  if (hit[key] === undefined || hit[key] === null) return '—'
  return toNumber(hit[key]).toFixed(4)
}

function formatScore(value: number): string {
  return Number(value || 0).toFixed(4)
}

interface ChannelHitView {
  key: string
  poolId: string
  poolName: string
  score: number
  extra: string
}

function valueExtra(hit: Hit): string {
  const parts: string[] = []
  const matched = text(hit.matched_term)
  if (matched) parts.push(`命中值：${matched}`)
  const matchType = text(hit.match_type)
  if (matchType) parts.push(matchType)
  const entityName = text(hit.entity_name)
  if (entityName && entityName !== matched) parts.push(`实体：${entityName}`)
  return parts.join(' · ')
}

function normalizeChannel(
  hits: Hit[],
  scoreKeys: string[],
  withValueExtra = false,
): ChannelHitView[] {
  return hits.map((hit, index) => ({
    key: `${hitId(hit)}-${index}`,
    poolId: hitId(hit),
    poolName: hitName(hit),
    score: hitScore(hit, scoreKeys),
    extra: withValueExtra ? valueExtra(hit) : '',
  }))
}

const bm25Hits = computed<Hit[]>(() => result.value?.bm25_hits || [])
const vectorHits = computed<Hit[]>(() => result.value?.vector_hits || [])
const valueHits = computed<Hit[]>(() => result.value?.value_hits || [])
const finalHits = computed<Hit[]>(
  () => result.value?.final_results || result.value?.recommended_pools || [],
)
const graphItems = computed<Hit[]>(() => result.value?.graph_completed || [])

const bm25View = computed<ChannelHitView[]>(() =>
  normalizeChannel(bm25Hits.value, ['bm25_score', 'score']),
)
const vectorView = computed<ChannelHitView[]>(() =>
  normalizeChannel(vectorHits.value, ['vector_score', 'score']),
)
const valueView = computed<ChannelHitView[]>(() =>
  normalizeChannel(valueHits.value, ['value_score', 'score'], true),
)

function channelsOf(hit: Hit): string[] {
  const channels = hit.channels
  const names: string[] = []
  if (channels && typeof channels === 'object' && !Array.isArray(channels)) {
    names.push(...Object.keys(channels as Record<string, unknown>))
  }
  if (!names.length) {
    if (hit.bm25_rank !== undefined) names.push('bm25')
    if (hit.vector_rank !== undefined) names.push('vector')
    if (hit.value_rank !== undefined) names.push('value')
  }
  return names
}

function channelLabel(channel: string): string {
  if (channel === 'bm25') return 'BM25'
  if (channel === 'vector') return '向量'
  if (channel === 'value') return '值反查'
  return channel
}

function completionLabel(type: unknown): string {
  const value = text(type).toUpperCase()
  if (value === 'JOIN_KEY') return '关联键'
  if (value === 'TIME_WATERMARK') return '时间水位列'
  if (value === 'PRIMARY_KEY') return '主键'
  if (value === 'RLS_COLUMN') return 'RLS 权限列'
  return value || '结构列'
}

const graphPoolIds = computed<Set<string>>(() => {
  const ids = new Set<string>()
  for (const item of graphItems.value) {
    const poolId = text(item.pool_id)
    if (poolId) ids.add(poolId)
  }
  return ids
})

function isGraphPool(hit: Hit): boolean {
  if (hit.graph_completed === true) return true
  const poolId = text(hit.pool_id)
  return Boolean(poolId && graphPoolIds.value.has(poolId))
}

interface FinalView {
  key: string
  rank: number
  poolId: string
  poolName: string
  channels: string[]
  rrfScore: string
  rerankScore: string
  graphCompleted: boolean
  completionLabel: string
}

const finalView = computed<FinalView[]>(() =>
  finalHits.value.map((hit, index) => {
    const graphCompleted = isGraphPool(hit)
    return {
      key: `${hitId(hit)}-${index}`,
      rank: index + 1,
      poolId: hitId(hit),
      poolName: hitName(hit),
      channels: channelsOf(hit).map(channelLabel),
      rrfScore: optionalScore(hit, 'rrf_score'),
      rerankScore: optionalScore(hit, 'rerank_score'),
      graphCompleted,
      completionLabel: graphCompleted ? completionLabel(hit.completion_type) : '',
    }
  }),
)

interface GraphItemView {
  key: string
  badge: string
  title: string
  poolId: string
  fieldName: string
  objects: string
  reason: string
}

const graphView = computed<GraphItemView[]>(() =>
  graphItems.value.map((item, index) => {
    const objectIds = Array.isArray(item.object_ids)
      ? item.object_ids.map((value) => text(value)).filter(Boolean)
      : []
    const fallbackObject = text(item.object_id)
    return {
      key: `${text(item.pool_id) || text(item.field_name)}-${index}`,
      badge: completionLabel(item.completion_type),
      title: text(item.pool_name) || text(item.field_name) || text(item.pool_id) || '结构字段',
      poolId: text(item.pool_id),
      fieldName: text(item.field_name),
      objects: objectIds.length ? objectIds.join('、') : fallbackObject,
      reason: text(item.reason),
    }
  }),
)

const relationHints = computed<string[]>(() => {
  const hints = result.value?.relation_hints || []
  if (hints.length) return hints
  return result.value?.relation_hint ? [result.value.relation_hint] : []
})

const paths = computed<string[]>(() =>
  (result.value?.paths || [])
    .filter((path) => Array.isArray(path) && path.length)
    .map((path) => path.map((node) => text(node)).join(' → ')),
)

const paramsText = computed<string>(() => {
  const params = (result.value?.params || {}) as Record<string, unknown>
  return `BM25 ${toNumber(params.bm25_weight, 0.4).toFixed(2)} · 向量 ${toNumber(
    params.vector_weight,
    0.6,
  ).toFixed(2)} · 实体值 ${toNumber(params.value_weight, 1).toFixed(2)} · RRF k ${toNumber(
    params.rrf_k,
    60,
  )}`
})

const valueGrounding = computed<ValueGroundingResult>(() => {
  const raw = result.value?.value_grounding as ValueGroundingResult | undefined
  if (!raw || typeof raw !== 'object') {
    return { dict_matches: [], master_matches: [] }
  }
  return {
    dict_matches: Array.isArray(raw.dict_matches) ? raw.dict_matches : [],
    master_matches: Array.isArray(raw.master_matches) ? raw.master_matches : [],
  }
})

const dictGroundingView = computed(() =>
  (valueGrounding.value.dict_matches || []).map((item, index) => ({
    key: `${item.dict_id || 'dict'}-${item.logical_code || index}`,
    matched: text(item.matched_text) || '—',
    label: text(item.display_label) || text(item.logical_code) || '—',
    code: text(item.logical_code),
    dictId: text(item.dict_id),
    poolId: text(item.pool_id),
  })),
)

const masterGroundingView = computed(() =>
  (valueGrounding.value.master_matches || []).map((item, index) => {
    const ambiguous = (item.ambiguous_roles || [])
      .map((option) => text(option.label) || text(option.pool_id))
      .filter(Boolean)
      .join('、')
    return {
      key: `${item.entity_id || 'master'}-${index}`,
      matched: text(item.matched_text) || '—',
      entityId: text(item.entity_id),
      canonical: text(item.canonical_value) || '—',
      role: text(item.resolved_role_label) || (ambiguous ? '待消歧' : ''),
      trigger: text(item.trigger_keyword),
      poolId: text(item.resolved_pool_id),
      ambiguous,
    }
  }),
)

interface ConnectedEntityView {
  key: string
  entityId: string
  canonical: string
  matched: string
  role: string
  trigger: string
  poolId: string
  ambiguous: string
}

const connectedEntities = computed<ConnectedEntityView[]>(() => {
  const seen = new Set<string>()
  const entities: ConnectedEntityView[] = []
  for (const item of masterGroundingView.value) {
    const key = item.entityId || item.canonical || item.matched
    if (!key || seen.has(key)) continue
    seen.add(key)
    entities.push({
      key,
      entityId: item.entityId,
      canonical: item.canonical,
      matched: item.matched,
      role: item.role,
      trigger: item.trigger,
      poolId: item.poolId,
      ambiguous: item.ambiguous,
    })
  }
  return entities
})

const hasGroundingDiagnosis = computed(
  () => dictGroundingView.value.length > 0 || masterGroundingView.value.length > 0,
)

interface FieldGroupView {
  key: string
  groupId: string
  groupName: string
  entityId: string
  matchedTerm: string
  fields: Array<{ poolId: string; poolName: string }>
}

const matchedFieldGroups = computed<RagMatchedFieldGroup[]>(() => {
  const list = result.value?.matched_field_groups
  if (!Array.isArray(list)) return []
  return list.filter(
    (item): item is RagMatchedFieldGroup => Boolean(item) && typeof item === 'object',
  )
})

const triggeredRules = computed<TriggeredBusinessRule[]>(() => {
  const list = result.value?.triggered_rules
  if (!Array.isArray(list)) return []
  return list.filter(
    (item): item is TriggeredBusinessRule => Boolean(item) && typeof item === 'object',
  )
})

const filteredNoiseCount = computed(() =>
  Math.max(0, Math.trunc(toNumber(result.value?.filtered_noise_count, 0))),
)

const fieldGroupView = computed<FieldGroupView[]>(() =>
  matchedFieldGroups.value.map((group, index) => {
    const poolIds = Array.isArray(group.pool_ids)
      ? group.pool_ids.map((item) => text(item)).filter(Boolean)
      : []
    const poolNames = Array.isArray(group.pool_names)
      ? group.pool_names.map((item) => text(item)).filter(Boolean)
      : []
    const fields = (poolIds.length ? poolIds : poolNames).map((poolId, fieldIndex) => ({
      poolId,
      poolName: poolNames[fieldIndex] || POOL_LABELS_BY_ID[poolId] || poolId,
    }))
    return {
      key: `${text(group.group_id) || 'group'}-${index}`,
      groupId: text(group.group_id),
      groupName: text(group.group_name) || text(group.group_id) || '未命名分组',
      entityId: text(group.entity_id),
      matchedTerm: text(group.matched_term),
      fields,
    }
  }),
)

const POOL_LABELS_BY_ID: Record<string, string> = {
  pool_prod_code: '产品代码',
  pool_prod_name: '产品名称',
  pool_prod_type: '产品类型',
  pool_prod_status: '产品状态',
  pool_holding_share: '持仓份额',
  pool_trade_date: '交易日期',
  pool_nav: '单位净值',
  pool_aum: '资产规模',
  pool_return_1m: '近1月收益率',
  pool_return_ytd: '今年以来收益率',
  pool_max_drawdown: '最大回撤',
  pool_volatility: '年化波动率',
}

const RULE_TYPE_LABELS: Record<string, string> = {
  NAMED_FILTER: '命名筛选',
  DEFAULT_SCOPE: '默认口径',
  TERM_CONVENTION: '术语口径',
}

function ruleTypeLabel(rule: TriggeredBusinessRule): string {
  const type = String(rule.rule_type || '').toUpperCase()
  return RULE_TYPE_LABELS[type] || text(rule.type_label) || type || '业务规则'
}

function ruleBadgeClass(rule: TriggeredBusinessRule): string {
  const type = String(rule.rule_type || '').toUpperCase()
  if (type === 'NAMED_FILTER') return 'border-blue-200 bg-blue-50 text-blue-700'
  if (type === 'DEFAULT_SCOPE') return 'border-violet-200 bg-violet-50 text-violet-700'
  return 'border-teal-200 bg-teal-50 text-teal-700'
}

onMounted(() => {
  void loadVersionsIfNeeded()
})
</script>

<template>
  <div class="space-y-4">
    <form
      class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm"
      @submit.prevent="simulateRecall"
    >
      <div class="flex flex-wrap items-end gap-3">
        <label class="min-w-[240px] flex-1 text-xs text-slate-600">
          <span class="mb-1 block font-medium">业务问句</span>
          <input
            v-model="question"
            class="w-full rounded-lg border border-slate-200 px-3 py-2 text-xs text-slate-800 outline-none transition focus:border-blue-400"
            placeholder="输入任意业务问句，例如：哪只产品最抗跌"
          />
        </label>
        <label class="min-w-[220px] text-xs text-slate-600">
          <span class="mb-1 block font-medium">待测索引版本</span>
          <select
            v-model="selectedIndex"
            class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs text-slate-700"
          >
            <option v-if="!versions.length" value="">当前线上 Alias（coke_semantic_active）</option>
            <option
              v-for="version in versions"
              :key="version.version_id"
              :value="version.es_index_name"
            >
              {{ version.version_id }}
              <template v-if="version.is_active">（当前线上）</template>
              · {{ version.es_index_name }}
            </option>
          </select>
        </label>
        <label class="text-xs text-slate-600">
          <span class="mb-1 block font-medium">Top K</span>
          <select
            v-model.number="topK"
            class="w-full rounded-lg border border-slate-200 px-2.5 py-2 text-xs text-slate-700"
          >
            <option :value="5">5</option>
            <option :value="10">10</option>
            <option :value="15">15</option>
            <option :value="20">20</option>
          </select>
        </label>
        <button
          type="submit"
          class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-60"
          :disabled="loading"
        >
          <Search class="h-3.5 w-3.5" />
          {{ loading ? '召回模拟中…' : '模拟召回' }}
        </button>
      </div>
      <p class="mt-2 text-[11px] leading-relaxed text-slate-500">
        同时观测 BM25 词法、ES 8.x dense_vector KNN 与实体值反查三路结果，经 RRF 融合与 Reranker 精排后自动补齐跨对象关系网图拓扑列。
      </p>
    </form>

    <div
      v-if="errorText"
      class="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700"
    >
      {{ errorText }}
    </div>

    <div
      v-if="!result && !loading"
      class="rounded-2xl border border-dashed border-slate-300 bg-white p-8 text-center text-xs text-slate-400"
    >
      输入问句并点击“模拟召回”，即可查看三路召回得分、RRF 融合排序与图拓扑补全结果。
    </div>

    <template v-if="result">
      <div class="flex flex-wrap items-center gap-2 rounded-2xl border border-slate-200 bg-white px-4 py-3 shadow-sm">
        <span class="inline-flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700">
          <Sparkles class="h-3 w-3" />
          索引：{{ result.es_index_name || '当前线上 Alias' }}
        </span>
        <span class="text-[11px] text-slate-500">{{ paramsText }}</span>
        <span class="text-[11px] text-slate-500">总耗时 {{ Number(result.total_ms || 0).toFixed(1) }} ms</span>
        <span class="ml-auto text-[11px] text-slate-400">
          BM25 {{ bm25View.length }} · 向量 {{ vectorView.length }} · 实体值 {{ valueView.length }} · 最终 {{ finalView.length }}
        </span>
      </div>

      <!-- Phase 10B：干净四件套预览 -->
      <div class="rounded-2xl border border-amber-200 bg-amber-50/30 p-4 shadow-sm">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-slate-800">干净四件套预览</span>
            <span class="inline-flex items-center rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
              实体 + 关系 + 字段分组 + 业务规则
            </span>
          </div>
          <span class="text-[11px] text-slate-500">主题分组召回 / 业务口径命中 / 噪声列硬隔离</span>
        </div>

        <div class="grid grid-cols-1 gap-3 lg:grid-cols-3">
          <div class="rounded-xl border border-sky-100 bg-white p-3">
            <div class="mb-2 flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-sky-800">命中字段分组（Aspect）</span>
              <span class="rounded-full border border-sky-200 bg-sky-50 px-2 py-0.5 text-[10px] font-semibold text-sky-700">
                {{ fieldGroupView.length }} 组
              </span>
            </div>
            <div
              v-if="!fieldGroupView.length"
              class="rounded-lg border border-dashed border-sky-200 p-4 text-center text-[11px] text-slate-400"
            >
              本次问句未命中字段分组主题词
            </div>
            <ul v-else class="space-y-2">
              <li
                v-for="group in fieldGroupView"
                :key="group.key"
                class="rounded-lg border border-sky-100 bg-sky-50/50 px-2.5 py-2"
              >
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-xs font-semibold text-slate-800">{{ group.groupName }}</span>
                  <span v-if="group.groupId" class="font-mono text-[10px] text-slate-400">
                    {{ group.groupId }}
                  </span>
                  <span
                    v-if="group.matchedTerm"
                    class="rounded-full border border-sky-200 bg-white px-1.5 py-0.5 text-[10px] text-sky-700"
                  >
                    命中词：{{ group.matchedTerm }}
                  </span>
                </div>
                <div v-if="group.fields.length" class="mt-1.5 flex flex-wrap gap-1">
                  <span
                    v-for="field in group.fields"
                    :key="field.poolId"
                    class="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-1.5 py-0.5 text-[10px] text-slate-700"
                    :title="field.poolId"
                  >
                    {{ field.poolName }}
                    <span class="font-mono text-[9px] text-slate-400">{{ field.poolId }}</span>
                  </span>
                </div>
              </li>
            </ul>
          </div>

          <div class="rounded-xl border border-violet-100 bg-white p-3">
            <div class="mb-2 flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-violet-800">命中业务口径规则</span>
              <span class="rounded-full border border-violet-200 bg-violet-50 px-2 py-0.5 text-[10px] font-semibold text-violet-700">
                {{ triggeredRules.length }} 条
              </span>
            </div>
            <div
              v-if="!triggeredRules.length"
              class="rounded-lg border border-dashed border-violet-200 p-4 text-center text-[11px] text-slate-400"
            >
              本次问句未触发业务口径与规则
            </div>
            <ul v-else class="space-y-2">
              <li
                v-for="(rule, index) in triggeredRules"
                :key="`recall-rule-${rule.rule_id || index}`"
                class="rounded-lg border border-violet-100 bg-violet-50/40 px-2.5 py-2"
              >
                <div class="flex flex-wrap items-center gap-1.5">
                  <span
                    class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                    :class="ruleBadgeClass(rule)"
                  >
                    {{ rule.rule_type || 'RULE' }} · {{ ruleTypeLabel(rule) }}
                  </span>
                  <span class="text-xs font-semibold text-slate-800">
                    {{ rule.rule_name || rule.rule_id || '未命名规则' }}
                  </span>
                </div>
                <p
                  v-if="rule.rule_prompt_text"
                  class="mt-1 text-[11px] leading-relaxed text-slate-600"
                >
                  {{ rule.rule_prompt_text }}
                </p>
              </li>
            </ul>
          </div>

          <div class="rounded-xl border border-emerald-100 bg-white p-3">
            <div class="mb-2 flex items-center justify-between gap-2">
              <span class="text-xs font-semibold text-emerald-800">噪声隔离统计</span>
              <span class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
                已过滤 {{ filteredNoiseCount }} 列
              </span>
            </div>
            <div class="rounded-lg border border-emerald-100 bg-emerald-50/50 px-3 py-3">
              <div class="flex items-baseline gap-1.5">
                <span class="text-2xl font-bold tabular-nums text-emerald-700">
                  {{ filteredNoiseCount }}
                </span>
                <span class="text-xs font-medium text-emerald-800">
                  个 ai_visible=false / JOIN_ONLY 噪声列已隔离
                </span>
              </div>
              <p class="mt-1.5 text-[11px] leading-relaxed text-slate-500">
                噪声列在 BM25 / 向量召回与候选组装阶段被硬过滤，绝不进入召回结果与 LLM Prompt，确保模型只看到唯一业务主键（如产品代码），无重名外键干扰。
              </p>
            </div>
          </div>
        </div>
      </div>

      <!-- Phase 7B：值级锚定与实体连通诊断 -->
      <div class="rounded-2xl border border-emerald-200 bg-emerald-50/30 p-4 shadow-sm">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-slate-800">值级锚定与实体连通诊断</span>
            <span class="inline-flex items-center rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
              字典命中 {{ dictGroundingView.length }} 项 · 主体命中 {{ masterGroundingView.length }} 项
            </span>
          </div>
          <span class="text-[11px] text-slate-500">标准字典精确匹配 / 主数据别名归一 / 角色触发词消歧</span>
        </div>

        <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
          <div class="rounded-xl border border-emerald-100 bg-white p-3">
            <div class="mb-2 text-xs font-semibold text-emerald-800">标准字典项命中</div>
            <div
              v-if="!dictGroundingView.length"
              class="rounded-lg border border-dashed border-emerald-200 p-4 text-center text-[11px] text-slate-400"
            >
              问句未命中低基数标准字典项
            </div>
            <ul v-else class="space-y-1.5">
              <li
                v-for="item in dictGroundingView"
                :key="item.key"
                class="flex flex-wrap items-center gap-1.5 rounded-lg border border-emerald-100 bg-emerald-50/60 px-2.5 py-2 text-[11px] text-emerald-800"
              >
                <span class="font-medium">「{{ item.matched }}」→ {{ item.label }}</span>
                <span v-if="item.code" class="font-mono text-[10px] text-emerald-600">({{ item.code }})</span>
                <span v-if="item.dictId" class="font-mono text-[10px] text-slate-400">dict={{ item.dictId }}</span>
                <span v-if="item.poolId" class="font-mono text-[10px] text-slate-400">pool={{ item.poolId }}</span>
              </li>
            </ul>
          </div>

          <div class="rounded-xl border border-sky-100 bg-white p-3">
            <div class="mb-2 text-xs font-semibold text-sky-800">主数据别名归一与角色触发词</div>
            <div
              v-if="!masterGroundingView.length"
              class="rounded-lg border border-dashed border-sky-200 p-4 text-center text-[11px] text-slate-400"
            >
              问句未命中高基数主数据主体
            </div>
            <ul v-else class="space-y-1.5">
              <li
                v-for="item in masterGroundingView"
                :key="item.key"
                class="rounded-lg border border-sky-100 bg-sky-50/60 px-2.5 py-2 text-[11px] text-sky-800"
              >
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium">「{{ item.matched }}」→ {{ item.role || '待确认角色' }}：{{ item.canonical }}</span>
                  <span v-if="item.entityId" class="font-mono text-[10px] text-slate-400">entity={{ item.entityId }}</span>
                </div>
                <div class="mt-1 flex flex-wrap gap-1.5 text-[10px] text-slate-500">
                  <span v-if="item.trigger" class="rounded-full border border-sky-200 bg-white px-1.5 py-0.5">
                    触发词：{{ item.trigger }}
                  </span>
                  <span v-if="item.poolId" class="rounded-full border border-slate-200 bg-white px-1.5 py-0.5 font-mono">
                    锚定字段：{{ item.poolId }}
                  </span>
                  <span v-if="item.ambiguous" class="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-amber-700">
                    候选角色：{{ item.ambiguous }}
                  </span>
                </div>
              </li>
            </ul>
          </div>
        </div>

        <div class="mt-3 rounded-xl border border-slate-200 bg-white p-3">
          <div class="mb-1.5 flex flex-wrap items-center gap-2 text-xs font-semibold text-slate-700">
            <span>参与连通的实体集合</span>
            <span class="text-[10px] font-normal text-slate-400">
              {{ connectedEntities.length ? `共 ${connectedEntities.length} 个业务实体` : '无主数据实体连通线索' }}
            </span>
          </div>
          <div v-if="connectedEntities.length" class="flex flex-wrap gap-1.5">
            <span
              v-for="entity in connectedEntities"
              :key="entity.key"
              class="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-600"
            >
              <span class="font-medium text-slate-800">{{ entity.canonical }}</span>
              <span v-if="entity.entityId" class="font-mono text-slate-400">{{ entity.entityId }}</span>
              <span v-if="entity.trigger" class="text-sky-600">· {{ entity.trigger }}</span>
            </span>
          </div>
          <div v-if="!hasGroundingDiagnosis" class="text-[11px] text-slate-400">
            当前问句未触发值级锚定线索，召回仅依赖 BM25 / 向量 / 关系图拓扑补全。
          </div>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-3 lg:grid-cols-3">
        <!-- BM25 词法命中 -->
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
          <div class="mb-2 flex items-center justify-between gap-2">
            <span class="text-sm font-semibold text-slate-800">BM25 词法命中</span>
            <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700">
              {{ bm25View.length }} 条
            </span>
          </div>
          <div
            v-if="!bm25View.length"
            class="rounded-xl border border-dashed border-slate-300 p-5 text-center text-xs text-slate-400"
          >
            词法路暂无命中
          </div>
          <ol v-else class="space-y-2">
            <li
              v-for="(hit, index) in bm25View.slice(0, 8)"
              :key="hit.key"
              class="rounded-xl border border-slate-100 bg-slate-50/70 px-2.5 py-2"
            >
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0">
                  <div class="truncate text-xs font-medium text-slate-800">
                    <span class="mr-1 font-mono text-[10px] text-slate-400">{{ index + 1 }}.</span>
                    {{ hit.poolName }}
                  </div>
                  <div class="truncate font-mono text-[10px] text-slate-400">{{ hit.poolId }}</div>
                </div>
                <span class="shrink-0 font-mono text-[11px] font-semibold text-blue-700">
                  {{ formatScore(hit.score) }}
                </span>
              </div>
            </li>
          </ol>
          <div v-if="bm25View.length > 8" class="mt-2 text-[10px] text-slate-400">
            仅展示前 8 条，共 {{ bm25View.length }} 条
          </div>
        </div>

        <!-- 向量 KNN 命中 -->
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
          <div class="mb-2 flex items-center justify-between gap-2">
            <span class="text-sm font-semibold text-slate-800">向量 KNN 命中</span>
            <span class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
              {{ vectorView.length }} 条
            </span>
          </div>
          <div
            v-if="!vectorView.length"
            class="rounded-xl border border-dashed border-slate-300 p-5 text-center text-xs text-slate-400"
          >
            向量路暂无命中
          </div>
          <ol v-else class="space-y-2">
            <li
              v-for="(hit, index) in vectorView.slice(0, 8)"
              :key="hit.key"
              class="rounded-xl border border-slate-100 bg-slate-50/70 px-2.5 py-2"
            >
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0">
                  <div class="truncate text-xs font-medium text-slate-800">
                    <span class="mr-1 font-mono text-[10px] text-slate-400">{{ index + 1 }}.</span>
                    {{ hit.poolName }}
                  </div>
                  <div class="truncate font-mono text-[10px] text-slate-400">{{ hit.poolId }}</div>
                </div>
                <span class="shrink-0 font-mono text-[11px] font-semibold text-emerald-700">
                  {{ formatScore(hit.score) }}
                </span>
              </div>
            </li>
          </ol>
          <div v-if="vectorView.length > 8" class="mt-2 text-[10px] text-slate-400">
            仅展示前 8 条，共 {{ vectorView.length }} 条
          </div>
        </div>

        <!-- 实体值反查命中 -->
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
          <div class="mb-2 flex items-center justify-between gap-2">
            <span class="text-sm font-semibold text-slate-800">实体值反查命中</span>
            <span class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700">
              {{ valueView.length }} 条
            </span>
          </div>
          <div
            v-if="!valueView.length"
            class="rounded-xl border border-dashed border-slate-300 p-5 text-center text-xs text-slate-400"
          >
            值反查路暂无命中
          </div>
          <ol v-else class="space-y-2">
            <li
              v-for="(hit, index) in valueView.slice(0, 8)"
              :key="hit.key"
              class="rounded-xl border border-slate-100 bg-slate-50/70 px-2.5 py-2"
            >
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0">
                  <div class="truncate text-xs font-medium text-slate-800">
                    <span class="mr-1 font-mono text-[10px] text-slate-400">{{ index + 1 }}.</span>
                    {{ hit.poolName }}
                  </div>
                  <div class="truncate font-mono text-[10px] text-slate-400">{{ hit.poolId }}</div>
                  <div v-if="hit.extra" class="mt-0.5 truncate text-[10px] text-amber-700">
                    {{ hit.extra }}
                  </div>
                </div>
                <span class="shrink-0 font-mono text-[11px] font-semibold text-amber-700">
                  {{ formatScore(hit.score) }}
                </span>
              </div>
            </li>
          </ol>
          <div v-if="valueView.length > 8" class="mt-2 text-[10px] text-slate-400">
            仅展示前 8 条，共 {{ valueView.length }} 条
          </div>
        </div>
      </div>

      <!-- RRF + Rerank 最终 Top K -->
      <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <div class="text-sm font-semibold text-slate-800">RRF + Rerank 最终 Top K 得分</div>
            <div class="mt-0.5 text-[11px] text-slate-400">
              RRF 倒数排名融合取 Top 40，经三轨 Reranker 精排后截断，并追加图拓扑补全字段
            </div>
          </div>
          <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-semibold text-slate-600">
            Top {{ finalView.length }}
          </span>
        </div>
        <div
          v-if="!finalView.length"
          class="rounded-xl border border-dashed border-slate-300 p-6 text-center text-xs text-slate-400"
        >
          本次召回无最终推荐字段
        </div>
        <div v-else class="custom-scrollbar max-h-[560px] overflow-auto">
          <table class="min-w-full text-left text-xs">
            <thead class="sticky top-0 bg-white text-[11px] uppercase tracking-wider text-slate-500">
              <tr>
                <th class="px-2 py-2">排名</th>
                <th class="px-2 py-2">语义字段</th>
                <th class="px-2 py-2">召回分路</th>
                <th class="px-2 py-2 text-right">RRF 得分</th>
                <th class="px-2 py-2 text-right">Rerank 得分</th>
                <th class="px-2 py-2">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in finalView"
                :key="item.key"
                class="border-t border-slate-100 align-top"
              >
                <td class="whitespace-nowrap px-2 py-2 font-mono text-[11px] text-slate-500">
                  #{{ item.rank }}
                </td>
                <td class="px-2 py-2">
                  <div class="font-medium text-slate-800">{{ item.poolName }}</div>
                  <div class="font-mono text-[10px] text-slate-400">{{ item.poolId }}</div>
                </td>
                <td class="px-2 py-2">
                  <div class="flex flex-wrap gap-1">
                    <span
                      v-for="channel in item.channels"
                      :key="channel"
                      class="rounded-full border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-600"
                    >
                      {{ channel }}
                    </span>
                    <span
                      v-if="!item.channels.length"
                      class="text-[10px] text-slate-400"
                    >
                      图补全追加
                    </span>
                  </div>
                </td>
                <td class="whitespace-nowrap px-2 py-2 text-right font-mono text-[11px] text-slate-600">
                  {{ item.rrfScore }}
                </td>
                <td class="whitespace-nowrap px-2 py-2 text-right font-mono text-[11px] font-semibold text-blue-700">
                  {{ item.rerankScore }}
                </td>
                <td class="whitespace-nowrap px-2 py-2">
                  <span
                    v-if="item.graphCompleted"
                    class="inline-flex items-center gap-1 rounded-full border border-purple-200 bg-purple-50 px-2 py-0.5 text-[10px] font-semibold text-purple-700"
                  >
                    <GitBranch class="h-3 w-3" />
                    图补全{{ item.completionLabel ? ` · ${item.completionLabel}` : '' }}
                  </span>
                  <span v-else class="text-[11px] text-emerald-600">精排命中</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- 关系网图拓扑自动补全 -->
      <div class="rounded-2xl border border-purple-200 bg-purple-50/30 p-4 shadow-sm">
        <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-slate-800">关系网图拓扑自动补全</span>
            <span class="inline-flex items-center gap-1 rounded-full border border-purple-200 bg-purple-50 px-2 py-0.5 text-[10px] font-semibold text-purple-700">
              <GitBranch class="h-3 w-3" />
              图补全 {{ graphView.length }} 项
            </span>
          </div>
          <span class="text-[11px] text-slate-500">自动跳过已熔断对象与语义字段</span>
        </div>

        <div
          v-if="!graphView.length"
          class="rounded-xl border border-dashed border-purple-200 bg-white/70 p-5 text-center text-xs text-slate-400"
        >
          本次召回未触发跨对象图拓扑补全
        </div>
        <ul v-else class="grid grid-cols-1 gap-2 md:grid-cols-2">
          <li
            v-for="item in graphView"
            :key="item.key"
            class="rounded-xl border border-purple-200 bg-white p-3"
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="inline-flex items-center gap-1 rounded-full border border-purple-200 bg-purple-50 px-2 py-0.5 text-[10px] font-semibold text-purple-700">
                <GitBranch class="h-3 w-3" />
                图补全
              </span>
              <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] text-slate-600">
                {{ item.badge }}
              </span>
              <span class="text-xs font-semibold text-slate-800">{{ item.title }}</span>
            </div>
            <div class="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-slate-500">
              <span v-if="item.poolId">语义字段：<span class="font-mono">{{ item.poolId }}</span></span>
              <span v-if="item.fieldName">物理列：<span class="font-mono">{{ item.fieldName }}</span></span>
              <span v-if="item.objects">对象：<span class="font-mono">{{ item.objects }}</span></span>
            </div>
            <div v-if="item.reason" class="mt-1 text-[11px] leading-relaxed text-slate-500">
              {{ item.reason }}
            </div>
          </li>
        </ul>

        <div
          v-if="relationHints.length || paths.length"
          class="mt-4 rounded-xl border border-purple-100 bg-white p-3"
        >
          <div class="mb-1.5 text-xs font-semibold text-slate-700">关系网图拓扑提示（注入 Prompt 上下文）</div>
          <ul v-if="relationHints.length" class="space-y-1">
            <li
              v-for="(hint, index) in relationHints"
              :key="index"
              class="rounded-lg bg-purple-50/60 px-2.5 py-1.5 text-[11px] leading-relaxed text-slate-600"
            >
              {{ hint }}
            </li>
          </ul>
          <div v-if="paths.length" class="mt-2 text-[11px] text-slate-500">
            最小连通路径：<span class="font-mono">{{ paths.join('；') }}</span>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
