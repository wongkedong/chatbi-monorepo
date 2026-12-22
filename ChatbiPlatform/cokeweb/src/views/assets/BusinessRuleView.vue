<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Plus, RefreshCw, ScrollText } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import CodeEditor from '@/components/CodeEditor.vue'
import { api } from '@/api/client'
import type {
  BusinessRuleCreate,
  BusinessRuleRecord,
  BusinessRuleUpdate,
  DomainOut,
  EntityRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

type RuleType = 'NAMED_FILTER' | 'DEFAULT_SCOPE' | 'TERM_CONVENTION'

const RULE_TABS: Array<{ value: RuleType; label: string; hint: string; cls: string }> = [
  {
    value: 'NAMED_FILTER',
    label: '命名筛选规则',
    hint: '如存续产品 / 大额申购',
    cls: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  },
  {
    value: 'DEFAULT_SCOPE',
    label: '实体默认口径',
    hint: '如默认最新交易日',
    cls: 'border-amber-200 bg-amber-50 text-amber-700',
  },
  {
    value: 'TERM_CONVENTION',
    label: '业务术语与时间约定',
    hint: '如今年以来 YTD',
    cls: 'border-violet-200 bg-violet-50 text-violet-700',
  },
]

const RULE_TYPE_OPTIONS = RULE_TABS

const rules = ref<BusinessRuleRecord[]>([])
const entities = ref<EntityRecord[]>([])
const domains = ref<DomainOut[]>([])
const loading = ref(false)
const activeType = ref<RuleType>('NAMED_FILTER')
const filterEntity = ref('')
const keywordInput = ref('')

const rulesByType = computed<Record<RuleType, BusinessRuleRecord[]>>(() => {
  const buckets: Record<RuleType, BusinessRuleRecord[]> = {
    NAMED_FILTER: [],
    DEFAULT_SCOPE: [],
    TERM_CONVENTION: [],
  }
  for (const rule of rules.value) {
    const type = (rule.rule_type || 'NAMED_FILTER') as RuleType
    if (buckets[type]) buckets[type].push(rule)
    else buckets.NAMED_FILTER.push(rule)
  }
  return buckets
})

const filteredRules = computed(() =>
  (rulesByType.value[activeType.value] || []).filter((rule) => {
    if (filterEntity.value && rule.entity_id !== filterEntity.value) return false
    return true
  }),
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function ruleTypeMeta(type?: string | null) {
  return (
    RULE_TABS.find((item) => item.value === type) || {
      value: 'TERM_CONVENTION' as RuleType,
      label: type || '业务规则',
      hint: '',
      cls: 'border-slate-200 bg-slate-50 text-slate-600',
    }
  )
}

function entityName(entityId?: string | null): string {
  if (!entityId) return '全域通用'
  return entities.value.find((item) => item.entity_id === entityId)?.entity_name || entityId
}

function addKeyword(): void {
  const raw = keywordInput.value.trim()
  if (!raw) return
  const words = raw
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter(Boolean)
  for (const word of words) {
    if (!ruleModal.form.trigger_keywords.includes(word)) {
      ruleModal.form.trigger_keywords.push(word)
    }
  }
  keywordInput.value = ''
}

function removeKeyword(word: string): void {
  ruleModal.form.trigger_keywords = ruleModal.form.trigger_keywords.filter(
    (item) => item !== word,
  )
}

function handleKeywordKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' || event.key === ',' || event.key === '，') {
    event.preventDefault()
    addKeyword()
  } else if (
    event.key === 'Backspace' &&
    !keywordInput.value &&
    ruleModal.form.trigger_keywords.length
  ) {
    ruleModal.form.trigger_keywords.pop()
  }
}

function parseFilterExpr(text: string): Record<string, unknown> {
  const trimmed = text.trim()
  if (!trimmed) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('过滤表达式不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('过滤表达式必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [ruleData, entityData, domainData] = await Promise.all([
      api.listBusinessRules(),
      api.listAssetEntities(),
      api.listDomains(),
    ])
    rules.value = ruleData
    entities.value = entityData
    domains.value = domainData
  } catch (error) {
    showToast(`加载业务口径规则失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

const ruleModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    rule_id: '',
    rule_name: '',
    rule_type: 'NAMED_FILTER' as RuleType,
    domain_id: 'dom_product',
    entity_id: '',
    trigger_keywords: [] as string[],
    filter_expr_text: '{}',
    rule_prompt_text: '',
    is_active: true,
  },
})

function openRuleModal(rule?: BusinessRuleRecord): void {
  ruleModal.error = ''
  keywordInput.value = ''
  if (rule) {
    ruleModal.mode = 'edit'
    ruleModal.form.rule_id = rule.rule_id
    ruleModal.form.rule_name = rule.rule_name
    ruleModal.form.rule_type = (rule.rule_type || activeType.value) as RuleType
    ruleModal.form.domain_id = rule.domain_id || 'dom_product'
    ruleModal.form.entity_id = rule.entity_id || ''
    ruleModal.form.trigger_keywords = [...(rule.trigger_keywords || [])]
    ruleModal.form.filter_expr_text = JSON.stringify(rule.filter_expr_json || {}, null, 2)
    ruleModal.form.rule_prompt_text = rule.rule_prompt_text || ''
    ruleModal.form.is_active = Boolean(rule.is_active)
  } else {
    ruleModal.mode = 'create'
    ruleModal.form.rule_id = ''
    ruleModal.form.rule_name = ''
    ruleModal.form.rule_type = activeType.value
    ruleModal.form.domain_id = domains.value[0]?.domain_id || 'dom_product'
    ruleModal.form.entity_id = filterEntity.value || ''
    ruleModal.form.trigger_keywords = []
    ruleModal.form.filter_expr_text = '{}'
    ruleModal.form.rule_prompt_text = ''
    ruleModal.form.is_active = true
  }
  ruleModal.open = true
}

async function saveRule(): Promise<void> {
  if (ruleModal.saving) return
  ruleModal.error = ''
  ruleModal.saving = true
  try {
    const ruleName = ruleModal.form.rule_name.trim()
    if (!ruleName) throw new Error('规则名称不能为空')
    const promptText = ruleModal.form.rule_prompt_text.trim()
    if (!promptText) throw new Error('口径规则说明不能为空')
    addKeyword()
    const keywords = [...ruleModal.form.trigger_keywords]
    if (ruleModal.form.rule_type === 'NAMED_FILTER' && !keywords.length) {
      throw new Error('命名筛选规则必须填写至少一个触发词')
    }
    const entityId = ruleModal.form.entity_id.trim() || null
    if (ruleModal.form.rule_type === 'DEFAULT_SCOPE' && !entityId) {
      throw new Error('实体默认口径必须绑定业务实体')
    }
    const filterExpr = parseFilterExpr(ruleModal.form.filter_expr_text)
    if (ruleModal.mode === 'create') {
      const payload: BusinessRuleCreate = {
        rule_id: ruleModal.form.rule_id.trim() || null,
        rule_name: ruleName,
        rule_type: ruleModal.form.rule_type,
        domain_id: ruleModal.form.domain_id.trim() || null,
        entity_id: entityId,
        trigger_keywords: keywords,
        filter_expr_json: filterExpr,
        rule_prompt_text: promptText,
        is_active: ruleModal.form.is_active,
      }
      await api.createBusinessRule(payload)
      showToast('业务口径规则已创建，已同步至 AI 召回索引')
    } else {
      const payload: BusinessRuleUpdate = {
        rule_name: ruleName,
        rule_type: ruleModal.form.rule_type,
        domain_id: ruleModal.form.domain_id.trim() || null,
        entity_id: entityId,
        trigger_keywords: keywords,
        filter_expr_json: filterExpr,
        rule_prompt_text: promptText,
        is_active: ruleModal.form.is_active,
      }
      await api.updateBusinessRule(ruleModal.form.rule_id, payload)
      showToast('业务口径规则已更新')
    }
    ruleModal.open = false
    activeType.value = ruleModal.form.rule_type
    await loadAll()
  } catch (error) {
    ruleModal.error = errorMessage(error)
  } finally {
    ruleModal.saving = false
  }
}

async function deleteRule(rule: BusinessRuleRecord): Promise<void> {
  if (!window.confirm(`确认删除业务口径规则「${rule.rule_name}」？`)) return
  try {
    await api.deleteBusinessRule(rule.rule_id)
    showToast('业务口径规则已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

watch(
  () => props.active,
  (active) => {
    if (active) void loadAll()
  },
)

onMounted(() => {
  if (props.active) void loadAll()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="业务口径与规则"
      description="集中维护命名筛选、实体默认防坑条件与业务术语时间口径，保存前自动校验引用字段与实体绑定，规则变更后热同步至 AI 召回索引以确保取数口径一致。"
    >
      <div class="flex flex-wrap items-center gap-2">
        <select
          v-model="filterEntity"
          class="h-9 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-700 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
        >
          <option value="">全部绑定实体</option>
          <option v-for="entity in entities" :key="entity.entity_id" :value="entity.entity_id">
            {{ entity.entity_name }}（{{ entity.entity_id }}）
          </option>
        </select>
      </div>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        当前类型 <span class="font-semibold text-slate-900">{{ filteredRules.length }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700 disabled:opacity-50"
        :disabled="loading"
        @click="loadAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新规则
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openRuleModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增业务规则
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="guideOpen = true"
      >
        📖 建模指南
      </button>
    </PageHeader>
    <ModelingGuideDrawer :open="guideOpen" @close="guideOpen = false" />

    <!-- 三类规则 Tab 切换 -->
    <div class="inline-flex max-w-full flex-wrap gap-1 rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
      <button
        v-for="tab in RULE_TABS"
        :key="tab.value"
        type="button"
        class="inline-flex items-center gap-2 rounded-xl px-4 py-2 text-left text-sm font-medium transition"
        :class="
          activeType === tab.value
            ? 'bg-blue-600 text-white shadow-sm'
            : 'text-slate-600 hover:bg-slate-100'
        "
        @click="activeType = tab.value"
      >
        <span class="whitespace-nowrap">{{ tab.label }}</span>
        <span
          class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
          :class="activeType === tab.value ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-500'"
        >
          {{ (rulesByType[tab.value] || []).length }}
        </span>
        <span
          class="hidden text-[11px] font-normal xl:inline"
          :class="activeType === tab.value ? 'text-blue-100' : 'text-slate-400'"
        >
          {{ tab.hint }}
        </span>
      </button>
    </div>

    <div v-if="filteredRules.length === 0" class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400">
      {{ loading ? '加载中…' : '暂无业务口径规则' }}
    </div>

    <div v-else class="space-y-3">
      <article v-for="rule in filteredRules" :key="rule.rule_id" class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <div class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-blue-50 text-blue-600">
                <ScrollText class="h-4 w-4" />
              </div>
              <h3 class="text-base font-semibold text-slate-900">{{ rule.rule_name }}</h3>
              <span
                class="rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                :class="ruleTypeMeta(rule.rule_type).cls"
              >
                {{ ruleTypeMeta(rule.rule_type).label }}
              </span>
              <span
                class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                :class="rule.is_active ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
              >
                {{ rule.is_active ? 'ACTIVE' : 'INACTIVE' }}
              </span>
            </div>
            <div class="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-500">
              <span class="font-mono text-blue-600">{{ rule.rule_id }}</span>
              <span>· 业务域：{{ rule.domain_id || '全域' }}</span>
              <span>· 绑定实体：{{ entityName(rule.entity_id) }}</span>
            </div>
          </div>
          <div class="flex shrink-0 items-center gap-2">
            <button class="text-xs font-medium text-blue-600 hover:text-blue-800" @click="openRuleModal(rule)">编辑</button>
            <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteRule(rule)">删除</button>
          </div>
        </div>

        <p class="mt-3 text-xs leading-relaxed text-slate-700">{{ rule.rule_prompt_text }}</p>

        <div class="mt-3 grid grid-cols-1 gap-2 lg:grid-cols-2">
          <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
            <div class="text-[10px] font-semibold uppercase tracking-wider text-slate-400">触发词</div>
            <div v-if="(rule.trigger_keywords || []).length" class="mt-1 flex flex-wrap gap-1">
              <span
                v-for="kw in rule.trigger_keywords"
                :key="kw"
                class="rounded-md bg-white px-1.5 py-0.5 text-[11px] text-slate-600 ring-1 ring-slate-200"
              >
                {{ kw }}
              </span>
            </div>
            <span v-else class="mt-1 block text-[11px] text-slate-400">无触发词</span>
          </div>
          <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
            <div class="text-[10px] font-semibold uppercase tracking-wider text-slate-400">过滤表达式</div>
            <pre class="custom-scrollbar mt-1 max-h-24 overflow-auto font-mono text-[11px] leading-relaxed text-slate-600">{{ JSON.stringify(rule.filter_expr_json || {}, null, 2) }}</pre>
          </div>
        </div>
      </article>
    </div>

    <!-- 业务规则编辑弹窗 -->
    <div
      v-if="ruleModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="ruleModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-3xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ ruleModal.mode === 'create' ? '新增业务口径规则' : '编辑业务口径规则' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="ruleModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">规则 ID（可留空自动生成）</label>
              <input
                v-model="ruleModal.form.rule_id"
                :disabled="ruleModal.mode === 'edit'"
                placeholder="例如 rule_active_prod"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">规则名称 *</label>
              <input
                v-model="ruleModal.form.rule_name"
                placeholder="例如 存续产品"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">规则类型 *</label>
              <select
                v-model="ruleModal.form.rule_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="opt in RULE_TYPE_OPTIONS" :key="opt.value" :value="opt.value">
                  {{ opt.label }}
                </option>
              </select>
              <div class="mt-1 text-[11px] text-slate-500">{{ ruleTypeMeta(ruleModal.form.rule_type).hint }}</div>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域 *</label>
              <select
                v-model="ruleModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
                <option v-if="!domains.some((d) => d.domain_id === ruleModal.form.domain_id)" :value="ruleModal.form.domain_id">
                  {{ ruleModal.form.domain_id || 'dom_product' }}
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                绑定业务实体{{ ruleModal.form.rule_type === 'DEFAULT_SCOPE' ? ' *' : '' }}
              </label>
              <select
                v-model="ruleModal.form.entity_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="">全域通用（不绑定实体）</option>
                <option v-for="entity in entities" :key="entity.entity_id" :value="entity.entity_id">
                  {{ entity.entity_name }}（{{ entity.entity_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                启用开关
              </label>
              <button
                type="button"
                class="flex h-[38px] w-full items-center justify-between rounded-lg border border-slate-300 bg-white px-3 text-sm transition"
                :class="ruleModal.form.is_active ? 'text-emerald-700' : 'text-slate-500'"
                @click="ruleModal.form.is_active = !ruleModal.form.is_active"
              >
                <span>{{ ruleModal.form.is_active ? '已启用（ACTIVE）' : '已停用（INACTIVE）' }}</span>
                <span
                  class="relative h-5 w-9 rounded-full transition"
                  :class="ruleModal.form.is_active ? 'bg-emerald-500' : 'bg-slate-300'"
                >
                  <span
                    class="absolute top-0.5 h-4 w-4 rounded-full bg-white shadow transition"
                    :class="ruleModal.form.is_active ? 'left-[18px]' : 'left-0.5'"
                  />
                </span>
              </button>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">
              触发关键词{{ ruleModal.form.rule_type === 'NAMED_FILTER' ? ' *' : '' }}（Enter 或逗号分隔）
            </label>
            <div class="rounded-lg border border-slate-300 bg-white p-2 focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/20">
              <div v-if="ruleModal.form.trigger_keywords.length" class="mb-1.5 flex flex-wrap gap-1.5">
                <span
                  v-for="word in ruleModal.form.trigger_keywords"
                  :key="word"
                  class="inline-flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700"
                >
                  {{ word }}
                  <button
                    type="button"
                    class="text-blue-400 transition hover:text-rose-500"
                    :aria-label="`移除触发词 ${word}`"
                    @click="removeKeyword(word)"
                  >
                    ×
                  </button>
                </span>
              </div>
              <input
                v-model="keywordInput"
                type="text"
                placeholder="例如：存续产品、在运作产品、大额申购"
                class="w-full bg-transparent text-xs text-slate-700 outline-none placeholder:text-slate-400"
                @keydown="handleKeywordKeydown"
              />
            </div>
            <div class="mt-1 text-[11px] text-slate-400">
              已配置 {{ ruleModal.form.trigger_keywords.length }} 个触发词标签；用户问句命中后将自动套用该口径规则。
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">口径规则说明 *（人类与 AI 可读）</label>
            <textarea
              v-model="ruleModal.form.rule_prompt_text"
              rows="3"
              placeholder="清晰说明该规则适用的业务场景、过滤条件与统计口径"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">结构化过滤条件（JSON 对象，仅引用已存在的 pool_id；可留空由自然语言说明为主）</label>
            <CodeEditor
              v-model="ruleModal.form.filter_expr_text"
              lang="json"
              min-height="140px"
              max-height="260px"
            />
          </div>
          <div v-if="ruleModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ ruleModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="ruleModal.open = false">取消</button>
          <button :disabled="ruleModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveRule">
            {{ ruleModal.saving ? '保存中…' : '保存业务规则' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
