<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Layers, Plus, RefreshCw, X } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import SemanticFieldStudio from '@/components/SemanticFieldStudio.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  DictionaryRecord,
  DomainOut,
  FieldPoolCreate,
  FieldPoolOut,
  FieldPoolUpdate,
  EntityRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const pools = ref<FieldPoolOut[]>([])
const domains = ref<DomainOut[]>([])
const objects = ref<DataObjectOut[]>([])
const entities = ref<EntityRecord[]>([])
const dictionaries = ref<DictionaryRecord[]>([])
const loading = ref(false)
const domainFilter = ref('')
const studioObjectId = ref('')

const studioOpen = ref(false)
const studioObjectName = ref('')

const filteredPools = computed(() =>
  domainFilter.value
    ? pools.value.filter((pool) => (pool.domain_id || 'dom_product') === domainFilter.value)
    : pools.value,
)

const selectedStudioObject = computed<DataObjectOut | null>(
  () => objects.value.find((obj) => obj.obj_id === studioObjectId.value) || null,
)

const entityMap = computed(() => {
  const map = new Map<string, string>()
  for (const entity of entities.value) map.set(entity.entity_id, entity.entity_name)
  return map
})

const dictMap = computed(() => {
  const map = new Map<string, string>()
  for (const dict of dictionaries.value) map.set(dict.dict_id, dict.dict_name)
  return map
})

const formulaCount = computed(
  () => pools.value.filter((pool) => pool.pool_kind === 'FORMULA').length,
)

const entityBoundCount = computed(
  () => pools.value.filter((pool) => Boolean(pool.entity_id)).length,
)

const dictBoundCount = computed(
  () => pools.value.filter((pool) => Boolean(pool.dict_id)).length,
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function additivityLabel(value?: string | null): string {
  if (value === 'SEMI_ADDITIVE_LAST') return '时点半可加'
  if (value === 'SEMI_ADDITIVE_AVG') return '时点均值'
  if (value === 'NON_ADDITIVE') return '不可加'
  return '完全可加'
}

function parseSynonyms(text: string): string[] {
  return Array.from(
    new Set(
      text
        .split(/[,，\n]/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  )
}

function parseEnumValues(text: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('枚举字典不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('枚举字典必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

function formatEnumDict(value?: Record<string, unknown> | null): string {
  if (!value) return '-'
  return Object.entries(value)
    .map(([key, val]) => `${key}: ${String(val)}`)
    .join(' / ')
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [poolData, domainData, objectData, entityData, dictData] = await Promise.all([
      api.listPools(),
      api.listDomains(),
      api.listObjects(),
      api.listAssetEntities(),
      api.listDictionaries(),
    ])
    pools.value = poolData
    domains.value = domainData
    objects.value = objectData
    entities.value = entityData
    dictionaries.value = dictData
    if (!studioObjectId.value || !objectData.some((obj) => obj.obj_id === studioObjectId.value)) {
      studioObjectId.value = objectData[0]?.obj_id || ''
    }
  } catch (error) {
    showToast(`加载语义字段失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function openStudio(): void {
  const objectId = studioObjectId.value
  if (!objectId) {
    showToast('请先选择要配置的数据对象', 'error')
    return
  }
  studioObjectName.value = selectedStudioObject.value?.obj_name || objectId
  studioOpen.value = true
}

onMounted(() => {
  if (props.active) void loadAll()
})

watch(
  () => props.active,
  (active) => {
    if (active) void loadAll()
  },
)

/* ----------------------------- 语义字段 / 衍生公式 CRUD ----------------------------- */

const poolModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    pool_id: '',
    pool_name: '',
    pool_desc: '',
    data_type: 'STRING',
    unit: '',
    lock_level: 'SOFT',
    is_time_axis: false,
    synonyms_text: '',
    enum_values_text: '',
    status: 'ACTIVE',
    domain_id: 'dom_product',
    pool_kind: 'BASE',
    formula_expr: '',
    formula_deps: [] as string[],
    additivity: 'ADDITIVE',
    entity_index_key: '',
    entity_id: '',
    dict_id: '',
    column_comment: '',
  },
})

const depPoolOptions = computed(() =>
  pools.value.filter((pool) => pool.pool_id !== poolModal.form.pool_id),
)

function toggleFormulaDep(poolId: string): void {
  const index = poolModal.form.formula_deps.indexOf(poolId)
  if (index >= 0) poolModal.form.formula_deps.splice(index, 1)
  else poolModal.form.formula_deps.push(poolId)
}

function openPoolModal(pool?: FieldPoolOut): void {
  poolModal.error = ''
  if (pool) {
    poolModal.mode = 'edit'
    poolModal.form.pool_id = pool.pool_id
    poolModal.form.pool_name = pool.pool_name
    poolModal.form.pool_desc = pool.pool_desc || ''
    poolModal.form.data_type = pool.data_type || 'STRING'
    poolModal.form.unit = pool.unit || ''
    poolModal.form.lock_level = pool.lock_level || 'SOFT'
    poolModal.form.is_time_axis = Boolean(pool.is_time_axis)
    poolModal.form.synonyms_text = (pool.synonyms || []).join(', ')
    poolModal.form.enum_values_text = pool.enum_values
      ? JSON.stringify(pool.enum_values, null, 2)
      : ''
    poolModal.form.status = pool.status || 'ACTIVE'
    poolModal.form.domain_id = pool.domain_id || 'dom_product'
    poolModal.form.pool_kind = pool.pool_kind || 'BASE'
    poolModal.form.formula_expr = pool.formula_expr || ''
    poolModal.form.formula_deps = [...(pool.formula_deps || [])]
    poolModal.form.additivity = pool.additivity || 'ADDITIVE'
    poolModal.form.entity_index_key = pool.entity_index_key || ''
    poolModal.form.entity_id = pool.entity_id || ''
    poolModal.form.dict_id = pool.dict_id || ''
    poolModal.form.column_comment = pool.column_comment || ''
  } else {
    poolModal.mode = 'create'
    poolModal.form.pool_id = ''
    poolModal.form.pool_name = ''
    poolModal.form.pool_desc = ''
    poolModal.form.data_type = 'STRING'
    poolModal.form.unit = ''
    poolModal.form.lock_level = 'SOFT'
    poolModal.form.is_time_axis = false
    poolModal.form.synonyms_text = ''
    poolModal.form.enum_values_text = ''
    poolModal.form.status = 'ACTIVE'
    poolModal.form.domain_id = domains.value[0]?.domain_id || 'dom_product'
    poolModal.form.pool_kind = 'BASE'
    poolModal.form.formula_expr = ''
    poolModal.form.formula_deps = []
    poolModal.form.additivity = 'ADDITIVE'
    poolModal.form.entity_index_key = ''
    poolModal.form.entity_id = ''
    poolModal.form.dict_id = ''
    poolModal.form.column_comment = ''
  }
  poolModal.open = true
}

async function savePool(): Promise<void> {
  if (poolModal.saving) return
  poolModal.error = ''
  const poolId = poolModal.form.pool_id.trim()
  const poolName = poolModal.form.pool_name.trim()
  if (!poolId) {
    poolModal.error = '语义字段 ID 不能为空'
    return
  }
  if (!poolName) {
    poolModal.error = '语义字段名称不能为空'
    return
  }
  let enumValues: Record<string, unknown> | null = null
  try {
    enumValues = parseEnumValues(poolModal.form.enum_values_text)
  } catch (error) {
    poolModal.error = errorMessage(error)
    return
  }
  const isFormula = poolModal.form.pool_kind === 'FORMULA'
  poolModal.saving = true
  try {
    if (poolModal.mode === 'create') {
      const payload: FieldPoolCreate = {
        pool_id: poolId,
        pool_name: poolName,
        pool_desc: poolModal.form.pool_desc.trim(),
        data_type: poolModal.form.data_type,
        unit: poolModal.form.unit.trim() || null,
        lock_level: poolModal.form.lock_level,
        is_time_axis: poolModal.form.is_time_axis,
        synonyms: parseSynonyms(poolModal.form.synonyms_text),
        enum_values: enumValues,
        status: poolModal.form.status,
        domain_id: poolModal.form.domain_id || 'dom_product',
        pool_kind: poolModal.form.pool_kind,
        formula_expr: isFormula ? poolModal.form.formula_expr.trim() : null,
        formula_deps: isFormula ? [...poolModal.form.formula_deps] : [],
        additivity: poolModal.form.additivity,
        entity_index_key: poolModal.form.entity_index_key || null,
        masking_rule: 'NONE',
        unmask_roles: [],
        scope_type: 'SHARED_POOL',
        column_comment: poolModal.form.column_comment,
        entity_id: poolModal.form.entity_id || null,
        dict_id: poolModal.form.dict_id || null,
        group_id: null,
        ai_visible: true,
        is_join_only: false,
      }
      await api.createPool(payload)
      showToast(`语义字段「${poolName}」已创建`)
    } else {
      const payload: FieldPoolUpdate = {
        pool_name: poolName,
        pool_desc: poolModal.form.pool_desc.trim(),
        data_type: poolModal.form.data_type,
        unit: poolModal.form.unit.trim() || null,
        lock_level: poolModal.form.lock_level,
        is_time_axis: poolModal.form.is_time_axis,
        synonyms: parseSynonyms(poolModal.form.synonyms_text),
        enum_values: enumValues,
        status: poolModal.form.status,
        domain_id: poolModal.form.domain_id || 'dom_product',
        pool_kind: poolModal.form.pool_kind,
        formula_expr: isFormula ? poolModal.form.formula_expr.trim() : null,
        formula_deps: isFormula ? [...poolModal.form.formula_deps] : [],
        additivity: poolModal.form.additivity,
        entity_index_key: poolModal.form.entity_index_key || null,
        column_comment: poolModal.form.column_comment,
        entity_id: poolModal.form.entity_id || null,
        dict_id: poolModal.form.dict_id || null,
      }
      await api.updatePool(poolId, payload)
      showToast(`语义字段「${poolName}」已更新`)
    }
    poolModal.open = false
    await loadAll()
  } catch (error) {
    poolModal.error = errorMessage(error)
  } finally {
    poolModal.saving = false
  }
}

async function deletePool(pool: FieldPoolOut): Promise<void> {
  if (!window.confirm(`确认删除语义字段「${pool.pool_name}」？关联映射将级联删除。`)) return
  try {
    await api.deletePool(pool.pool_id)
    showToast('语义字段已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="语义字段与公式"
      description="统一管理语义字段名称、同义词、主/副映射、衍生公式与标准字典绑定，并支持字段可见性与仅关联外键标记，为 AI 召回与确定性 SQL 编译提供干净字段供给。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        语义字段 <span class="font-semibold text-slate-900">{{ pools.length }}</span>
      </span>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        公式 <span class="font-semibold text-slate-900">{{ formulaCount }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openPoolModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增语义字段
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="loadAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新
      </button>
    </PageHeader>

    <p class="text-xs leading-relaxed text-slate-500">
      当前已绑定业务实体 {{ entityBoundCount }} 个语义字段、绑定标准字典 {{ dictBoundCount }} 个语义字段；RLS 与敏感列脱敏策略已统一归口至「治理与安全中心 → 安全与权限策略」。
    </p>

    <!-- 承接 Phase 6A 语义字段配置台 -->
    <div class="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-slate-200 bg-white px-4 py-3 shadow-card">
      <div class="flex items-center gap-2">
        <Layers class="h-4 w-4 text-blue-600" />
        <div>
          <div class="text-sm font-semibold text-slate-800">语义字段配置台（按物理对象导入）</div>
          <div class="mt-0.5 text-xs text-slate-500">
            选择数据对象一键导入 SQL 输出列并维护中文业务名、同义词、字段角色与跨表共享语义字段归属。
          </div>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <select
          v-model="studioObjectId"
          class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
        >
          <option value="">请选择数据对象</option>
          <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
            {{ obj.obj_name }}（{{ obj.obj_id }}）
          </option>
        </select>
        <button
          type="button"
          class="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openStudio"
        >
          打开语义字段配置台
        </button>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2">
      <label class="text-xs font-medium text-slate-500">业务域筛选</label>
      <select
        v-model="domainFilter"
        class="h-9 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-700 shadow-sm focus:border-blue-500 focus:outline-none"
      >
        <option value="">全部业务域</option>
        <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
          {{ domain.domain_name }}（{{ domain.domain_id }}）
        </option>
      </select>
    </div>

    <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">语义字段</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">所属业务实体</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">标准字典</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">口径锁 / 可加性</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">同义词</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">枚举字典</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr
              v-for="pool in filteredPools"
              :key="pool.pool_id"
              class="align-top hover:bg-slate-50/60"
            >
              <td class="min-w-[230px] px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-slate-800">{{ pool.pool_name }}</span>
                  <span
                    class="rounded border px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      pool.pool_kind === 'FORMULA'
                        ? 'border-indigo-200 bg-indigo-50 text-indigo-700'
                        : 'border-slate-200 bg-slate-50 text-slate-500'
                    "
                  >
                    {{ pool.pool_kind === 'FORMULA' ? '衍生公式' : '基础池' }}
                  </span>
                  <span
                    v-if="pool.masking_rule && pool.masking_rule !== 'NONE'"
                    class="rounded border border-rose-200 bg-rose-50 px-1.5 py-0.5 text-[10px] text-rose-700"
                  >
                    脱敏 {{ pool.masking_rule }}
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ pool.pool_id }}</div>
                <div v-if="pool.pool_desc" class="mt-1 max-w-xs text-[11px] leading-relaxed text-slate-500">
                  {{ pool.pool_desc }}
                </div>
                <div v-if="pool.pool_kind === 'FORMULA' && pool.formula_expr" class="mt-1 rounded-md border border-indigo-100 bg-indigo-50 px-2 py-1 font-mono text-[10px] text-indigo-700">
                  {{ pool.formula_expr }}
                </div>
              </td>
              <td class="min-w-[140px] px-4 py-3 text-xs">
                <span v-if="pool.entity_id" class="font-medium text-slate-700">
                  {{ entityMap.get(pool.entity_id) || pool.entity_id }}
                </span>
                <span v-else class="text-slate-400">未绑定</span>
                <div v-if="pool.entity_id" class="mt-0.5 font-mono text-[10px] text-slate-400">
                  {{ pool.entity_id }}
                </div>
              </td>
              <td class="min-w-[130px] px-4 py-3 text-xs">
                <span v-if="pool.dict_id" class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 font-medium text-blue-700">
                  {{ dictMap.get(pool.dict_id) || pool.dict_id }}
                </span>
                <span v-else class="text-slate-400">未绑定</span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-xs">
                <span
                  class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                  :class="
                    pool.lock_level === 'HARD'
                      ? 'border-rose-200 bg-rose-50 text-rose-700'
                      : 'border-sky-200 bg-sky-50 text-sky-700'
                  "
                >
                  {{ pool.lock_level }}
                </span>
                <div class="mt-1 text-[11px] text-slate-500">{{ additivityLabel(pool.additivity) }}</div>
              </td>
              <td class="min-w-[170px] px-4 py-3">
                <div v-if="pool.synonyms && pool.synonyms.length" class="flex flex-wrap gap-1">
                  <span
                    v-for="syn in pool.synonyms"
                    :key="syn"
                    class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600"
                  >
                    {{ syn }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td class="min-w-[180px] px-4 py-3">
                <code
                  v-if="pool.enum_values"
                  class="inline-block rounded-lg border border-indigo-100 bg-indigo-50 px-2 py-1 text-[11px] leading-relaxed text-indigo-700"
                >
                  {{ formatEnumDict(pool.enum_values) }}
                </code>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    pool.status === 'ACTIVE'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-slate-100 text-slate-500'
                  "
                >
                  {{ pool.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  type="button"
                  class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800"
                  @click="openPoolModal(pool)"
                >
                  编辑
                </button>
                <button
                  type="button"
                  class="text-xs font-medium text-rose-500 hover:text-rose-700"
                  @click="deletePool(pool)"
                >
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="filteredPools.length === 0">
              <td colspan="8" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无语义字段' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 语义字段编辑弹窗 -->
    <div
      v-if="poolModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-sm"
      @click.self="poolModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-3xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ poolModal.mode === 'create' ? '新增语义字段' : '编辑语义字段' }}
          </h3>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            @click="poolModal.open = false"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">语义字段 ID *</label>
              <input
                v-model="poolModal.form.pool_id"
                :disabled="poolModal.mode === 'edit'"
                type="text"
                placeholder="例如 pool_total_asset"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm disabled:bg-slate-100"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">语义字段名称 *</label>
              <input
                v-model="poolModal.form.pool_name"
                type="text"
                placeholder="例如 总资产"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务实体（可选）</label>
              <select
                v-model="poolModal.form.entity_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="">不绑定业务实体</option>
                <option
                  v-for="entity in entities"
                  :key="entity.entity_id"
                  :value="entity.entity_id"
                >
                  {{ entity.entity_name }}（{{ entity.entity_id }}）
                </option>
              </select>
              <div class="mt-1 text-[11px] text-slate-400">归属业务实体后可参与 Phase 7B 单库实体下降编译</div>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">绑定标准字典（可选）</label>
              <select
                v-model="poolModal.form.dict_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="">不绑定标准字典</option>
                <option
                  v-for="dict in dictionaries"
                  :key="dict.dict_id"
                  :value="dict.dict_id"
                >
                  {{ dict.dict_name }}（{{ dict.dict_id }}）
                </option>
              </select>
              <div class="mt-1 text-[11px] text-slate-400">枚举过滤将按数据源自动翻译为物理值</div>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
              <select
                v-model="poolModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">字段类型</label>
              <select
                v-model="poolModal.form.data_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="STRING">STRING</option>
                <option value="NUMBER">NUMBER</option>
                <option value="DATE">DATE</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">字段形态</label>
              <select
                v-model="poolModal.form.pool_kind"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="BASE">基础池（BASE）</option>
                <option value="FORMULA">衍生公式池（FORMULA）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">口径锁级别</label>
              <select
                v-model="poolModal.form.lock_level"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="SOFT">SOFT（允许单表降级）</option>
                <option value="HARD">HARD（强绑定主映射对象）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">可加性</label>
              <select
                v-model="poolModal.form.additivity"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="ADDITIVE">完全可加</option>
                <option value="SEMI_ADDITIVE_LAST">时点半可加（期末时点）</option>
                <option value="SEMI_ADDITIVE_AVG">时点平均</option>
                <option value="NON_ADDITIVE">不可加</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">单位</label>
              <input
                v-model="poolModal.form.unit"
                type="text"
                placeholder="例如 元 / % / 份"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="poolModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
            <div class="flex items-end">
              <label class="flex h-[38px] items-center gap-2 text-sm text-slate-700">
                <input
                  v-model="poolModal.form.is_time_axis"
                  type="checkbox"
                  class="h-4 w-4 rounded border-slate-300 accent-blue-600"
                />
                标记为时间轴语义字段
              </label>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">语义说明</label>
              <input
                v-model="poolModal.form.pool_desc"
                type="text"
                placeholder="字段业务口径与含义说明"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">同义词（逗号或换行分隔）</label>
              <input
                v-model="poolModal.form.synonyms_text"
                type="text"
                placeholder="例如：总资产, 资产总计, 规模合计"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">枚举字典（JSON 对象，可留空）</label>
              <textarea
                v-model="poolModal.form.enum_values_text"
                rows="3"
                placeholder='例如：{"权益类": "01", "固收类": "02", "混合类": "03"}'
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-xs text-slate-700"
              ></textarea>
            </div>
          </div>

          <div
            v-if="poolModal.form.pool_kind === 'FORMULA'"
            class="space-y-3 rounded-xl border border-indigo-100 bg-indigo-50/60 p-3"
          >
            <div>
              <label class="mb-1 block text-xs font-medium text-indigo-800">公式表达式 *</label>
              <textarea
                v-model="poolModal.form.formula_expr"
                rows="3"
                placeholder="ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)"
                class="w-full rounded-lg border border-indigo-200 bg-white px-3 py-2 font-mono text-xs text-slate-700 focus:border-indigo-500 focus:outline-none"
              ></textarea>
              <div class="mt-1 text-[11px] text-indigo-600">
                使用 <code class="font-mono">${pool_id}</code> 占位符引用基础语义字段，保存时校验依赖存在且无循环依赖。
              </div>
            </div>
            <div>
              <div class="mb-1.5 text-xs font-medium text-indigo-800">公式依赖语义字段（可勾选）</div>
              <div v-if="depPoolOptions.length" class="grid max-h-36 grid-cols-1 gap-1 overflow-y-auto sm:grid-cols-2">
                <label
                  v-for="dep in depPoolOptions"
                  :key="dep.pool_id"
                  class="inline-flex items-center gap-1.5 rounded-lg border border-indigo-100 bg-white px-2 py-1 text-[11px] text-slate-700"
                >
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 rounded border-slate-300 accent-indigo-600"
                    :checked="poolModal.form.formula_deps.includes(dep.pool_id)"
                    @change="toggleFormulaDep(dep.pool_id)"
                  />
                  <span>{{ dep.pool_name }}</span>
                  <span class="font-mono text-indigo-500">{{ dep.pool_id }}</span>
                </label>
              </div>
              <div v-else class="text-[11px] text-indigo-400">暂无可选依赖语义字段</div>
            </div>
          </div>

          <div v-if="poolModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ poolModal.error }}
          </div>
        </div>

        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="poolModal.open = false"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="poolModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="savePool"
          >
            {{ poolModal.saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <SemanticFieldStudio
      :open="studioOpen"
      :object-id="studioObjectId || null"
      :object-name="studioObjectName"
      @close="studioOpen = false"
      @changed="loadAll"
    />
  </section>
</template>
