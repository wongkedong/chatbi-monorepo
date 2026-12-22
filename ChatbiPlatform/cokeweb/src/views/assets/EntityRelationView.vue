<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Plus, RefreshCw, X } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import EntityRelationCanvas from '@/components/EntityRelationCanvas.vue'
import { api } from '@/api/client'
import type {
  EntityRecord,
  EntityRelationRecord,
  EntityRelationUpdatePayload,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

const entities = ref<EntityRecord[]>([])
const relations = ref<EntityRelationRecord[]>([])
const loading = ref(false)

const drawerOpen = ref(false)
const drawerMode = ref<'create' | 'edit'>('create')
const drawerSaving = ref(false)
const drawerError = ref('')
const editingRelationId = ref('')
const keywordInput = ref('')
const physicalOverrideOpen = ref(false)

interface PhysicalOverrideRow {
  datasource_id: string
  source_field: string
  target_field: string
}

const form = reactive({
  source_entity_id: '',
  target_entity_id: '',
  cardinality: '1:N',
  join_type: 'LEFT',
  relation_label: '',
  trigger_keywords: [] as string[],
  join_keys: [{ source_key: '', target_key: '' }] as Array<{
    source_key: string
    target_key: string
  }>,
  time_align_mode: 'NONE',
  is_active: true,
  physical_overrides: [] as PhysicalOverrideRow[],
})

const CARDINALITIES = ['1:1', '1:N', 'N:1', 'N:M']
const TIME_ALIGN_MODES = [
  { value: 'NONE', label: 'NONE（不对齐）' },
  { value: 'COMMON_WATERMARK', label: 'COMMON_WATERMARK（公共水位线对齐）' },
]

const sourceEntity = computed<EntityRecord | null>(
  () => entities.value.find((item) => item.entity_id === form.source_entity_id) || null,
)
const targetEntity = computed<EntityRecord | null>(
  () => entities.value.find((item) => item.entity_id === form.target_entity_id) || null,
)

const samePairRelations = computed(() =>
  relations.value.filter(
    (item) =>
      item.source_entity_id === form.source_entity_id &&
      item.target_entity_id === form.target_entity_id,
  ),
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function entityName(entityId: string): string {
  const entity = entities.value.find((item) => item.entity_id === entityId)
  return entity ? `${entity.entity_name}` : entityId
}

function cardinalityClass(cardinality?: string): string {
  if (cardinality === 'N:M') return 'border-violet-200 bg-violet-50 text-violet-700'
  if (cardinality === '1:N' || cardinality === 'N:1') {
    return 'border-blue-200 bg-blue-50 text-blue-700'
  }
  return 'border-slate-200 bg-slate-100 text-slate-600'
}

function joinKeysText(relation: EntityRelationRecord): string {
  const keys = relation.join_keys || []
  if (!keys.length) return '-'
  return keys
    .map((item) => {
      const sourceKey =
        item.source_key || item.left_field || item.left || item.source || ''
      const targetKey =
        item.target_key || item.right_field || item.right || item.target || ''
      return `${sourceKey || '?'} = ${targetKey || '?'}`
    })
    .join(', ')
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [entityData, relationData] = await Promise.all([
      api.listAssetEntities(),
      api.listEntityRelations(),
    ])
    entities.value = entityData
    relations.value = relationData
  } catch (error) {
    showToast(`加载实体关系失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function resetForm(): void {
  form.source_entity_id = ''
  form.target_entity_id = ''
  form.cardinality = '1:N'
  form.join_type = 'LEFT'
  form.relation_label = ''
  form.trigger_keywords = []
  form.join_keys = [{ source_key: '', target_key: '' }]
  form.time_align_mode = 'NONE'
  form.is_active = true
  form.physical_overrides = []
  physicalOverrideOpen.value = false
  keywordInput.value = ''
  drawerError.value = ''
}

function parsePhysicalOverrides(raw?: Record<string, unknown> | null): PhysicalOverrideRow[] {
  if (!raw || typeof raw !== 'object') return []
  const rows: PhysicalOverrideRow[] = []
  for (const [dsId, value] of Object.entries(raw)) {
    if (!dsId) continue
    const pushPair = (left: unknown, right: unknown) => {
      const sourceField = String(left || '').trim()
      const targetField = String(right || '').trim()
      if (sourceField || targetField) {
        rows.push({ datasource_id: dsId, source_field: sourceField, target_field: targetField })
      }
    }
    if (Array.isArray(value)) {
      for (const item of value) {
        if (!item || typeof item !== 'object') continue
        const pair = item as Record<string, unknown>
        pushPair(
          pair.source_field ?? pair.source_col ?? pair.source_key ?? pair.left_field ?? pair.left ?? pair.source,
          pair.target_field ?? pair.target_col ?? pair.target_key ?? pair.right_field ?? pair.right ?? pair.target,
        )
      }
    } else if (value && typeof value === 'object') {
      const pair = value as Record<string, unknown>
      const singleLeft =
        pair.source_field ?? pair.source_col ?? pair.source_key ?? pair.left_field ?? pair.left ?? pair.source
      const singleRight =
        pair.target_field ?? pair.target_col ?? pair.target_key ?? pair.right_field ?? pair.right ?? pair.target
      if (singleLeft !== undefined || singleRight !== undefined) {
        pushPair(singleLeft, singleRight)
      } else {
        for (const [leftKey, rightVal] of Object.entries(pair)) {
          if (typeof rightVal === 'string') pushPair(leftKey, rightVal)
        }
      }
    }
  }
  return rows
}

function buildPhysicalOverridePayload(): Record<string, unknown> {
  const grouped: Record<string, Array<{ source_field: string; target_field: string }>> = {}
  for (const row of form.physical_overrides) {
    const dsId = row.datasource_id.trim()
    const sourceField = row.source_field.trim()
    const targetField = row.target_field.trim()
    if (!dsId || !sourceField || !targetField) continue
    if (!grouped[dsId]) grouped[dsId] = []
    grouped[dsId].push({ source_field: sourceField, target_field: targetField })
  }
  return grouped
}

const physicalOverrideCount = computed(
  () =>
    form.physical_overrides.filter(
      (row) => row.datasource_id.trim() && row.source_field.trim() && row.target_field.trim(),
    ).length,
)

function addPhysicalOverrideRow(): void {
  form.physical_overrides.push({
    datasource_id: 'ds_default_pg',
    source_field: '',
    target_field: '',
  })
}

function removePhysicalOverrideRow(index: number): void {
  form.physical_overrides.splice(index, 1)
}

function preferredKeyFor(entity: EntityRecord | null): string {
  if (!entity) return ''
  for (const bucket of entity.datasource_buckets || []) {
    const anchor = (bucket.anchor || [])[0]
    if (anchor?.business_key_col) return anchor.business_key_col
  }
  const firstBinding = entity.bindings?.[0]
  return firstBinding?.business_key_col || ''
}

function openCreateDrawer(sourceId = '', targetId = ''): void {
  resetForm()
  drawerMode.value = 'create'
  editingRelationId.value = ''
  form.source_entity_id = sourceId
  form.target_entity_id = targetId
  const sourceKey = preferredKeyFor(sourceEntity.value)
  const targetKey = preferredKeyFor(targetEntity.value)
  form.join_keys = [{ source_key: sourceKey, target_key: targetKey }]
  drawerOpen.value = true
}

function openEditDrawer(relation: EntityRelationRecord): void {
  resetForm()
  drawerMode.value = 'edit'
  editingRelationId.value = relation.relation_id
  form.source_entity_id = relation.source_entity_id
  form.target_entity_id = relation.target_entity_id
  form.cardinality = relation.cardinality || '1:N'
  form.join_type = relation.join_type || 'LEFT'
  form.relation_label = relation.relation_label || ''
  form.trigger_keywords = [...(relation.trigger_keywords || [])]
  const keys = relation.join_keys || []
  form.join_keys = keys.length
    ? keys.map((item) => {
        const raw = item as Record<string, unknown>
        return {
          source_key: String(
            raw.source_key ?? raw.left_field ?? raw.left ?? raw.source ?? '',
          ),
          target_key: String(
            raw.target_key ?? raw.right_field ?? raw.right ?? raw.target ?? '',
          ),
        }
      })
    : [{ source_key: '', target_key: '' }]
  form.time_align_mode = relation.time_align_mode || 'NONE'
  form.is_active = relation.is_active !== false
  form.physical_overrides = parsePhysicalOverrides(relation.physical_override_json)
  physicalOverrideOpen.value = form.physical_overrides.length > 0
  drawerOpen.value = true
}

function closeDrawer(): void {
  if (drawerSaving.value) return
  drawerOpen.value = false
  drawerError.value = ''
}

function addKeyword(): void {
  const raw = keywordInput.value.trim()
  if (!raw) return
  const words = raw
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter(Boolean)
  for (const word of words) {
    if (!form.trigger_keywords.includes(word)) form.trigger_keywords.push(word)
  }
  keywordInput.value = ''
}

function removeKeyword(word: string): void {
  form.trigger_keywords = form.trigger_keywords.filter((item) => item !== word)
}

function handleKeywordKeydown(event: KeyboardEvent): void {
  if (event.key === 'Enter' || event.key === ',' || event.key === '，') {
    event.preventDefault()
    addKeyword()
  } else if (event.key === 'Backspace' && !keywordInput.value && form.trigger_keywords.length) {
    form.trigger_keywords.pop()
  }
}

function addJoinKeyRow(): void {
  form.join_keys.push({ source_key: '', target_key: '' })
}

function removeJoinKeyRow(index: number): void {
  if (form.join_keys.length <= 1) {
    form.join_keys[0] = { source_key: '', target_key: '' }
    return
  }
  form.join_keys.splice(index, 1)
}

function validateForm(): string {
  if (!form.source_entity_id || !form.target_entity_id) {
    return '请选择源实体与目标实体'
  }
  if (form.source_entity_id === form.target_entity_id) {
    return '不支持将业务实体关联到自身'
  }
  if (!form.relation_label.trim()) return '关系角色简述（relation_label）不能为空'
  const pairs = form.join_keys
    .map((item) => ({
      source_key: item.source_key.trim(),
      target_key: item.target_key.trim(),
    }))
    .filter((item) => item.source_key || item.target_key)
  if (!pairs.length) return '至少配置一组逻辑关联键配对'
  if (pairs.some((item) => !item.source_key || !item.target_key)) {
    return '每组逻辑关联键的源键与目标键均不能为空'
  }
  for (const row of form.physical_overrides) {
    const dsId = row.datasource_id.trim()
    const sourceField = row.source_field.trim()
    const targetField = row.target_field.trim()
    if (!dsId && !sourceField && !targetField) continue
    if (!dsId || !sourceField || !targetField) {
      return '物理列覆盖每一行都必须填写数据源 ID、起点物理列与终点物理列'
    }
  }
  return ''
}

async function saveRelation(): Promise<void> {
  if (drawerSaving.value) return
  drawerError.value = validateForm()
  if (drawerError.value) return
  drawerSaving.value = true
  const joinKeys = form.join_keys.map((item) => ({
    source_key: item.source_key.trim(),
    target_key: item.target_key.trim(),
  }))
  const physicalOverride = buildPhysicalOverridePayload()
  try {
    if (drawerMode.value === 'create') {
      await api.createEntityRelation({
        source_entity_id: form.source_entity_id,
        target_entity_id: form.target_entity_id,
        cardinality: form.cardinality,
        join_type: form.join_type,
        relation_label: form.relation_label.trim(),
        trigger_keywords: [...form.trigger_keywords],
        join_keys: joinKeys,
        join_keys_json: joinKeys,
        physical_override_json: physicalOverride,
        time_align_mode: form.time_align_mode,
        is_active: form.is_active,
      })
      showToast(`已创建实体关系「${form.relation_label.trim()}」`)
    } else {
      const payload: EntityRelationUpdatePayload = {
        cardinality: form.cardinality,
        join_type: form.join_type,
        relation_label: form.relation_label.trim(),
        trigger_keywords: [...form.trigger_keywords],
        join_keys: joinKeys,
        join_keys_json: joinKeys,
        physical_override_json: physicalOverride,
        time_align_mode: form.time_align_mode,
        is_active: form.is_active,
      }
      await api.updateEntityRelation(editingRelationId.value, payload)
      showToast(`已更新实体关系「${form.relation_label.trim()}」`)
    }
    drawerOpen.value = false
    await loadAll()
  } catch (error) {
    drawerError.value = errorMessage(error)
  } finally {
    drawerSaving.value = false
  }
}

async function deleteRelation(relation: EntityRelationRecord): Promise<void> {
  if (
    !window.confirm(
      `确认删除关系「${relation.relation_label}」（${entityName(relation.source_entity_id)} → ${entityName(relation.target_entity_id)}）？`,
    )
  ) {
    return
  }
  try {
    await api.deleteEntityRelation(relation.relation_id)
    showToast('实体关系已删除')
    await loadAll()
    if (editingRelationId.value === relation.relation_id) drawerOpen.value = false
  } catch (error) {
    showToast(`删除关系失败：${errorMessage(error)}`, 'error')
  }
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
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="实体关系网图"
      description="作为全站唯一关系配置入口编排实体关系白名单、角色触发词与逻辑关联键，保存后自动向同库派生同步物理对象关系，为跨表 JOIN 寻路提供一致拓扑。"
    >
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openCreateDrawer()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增实体关系
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="loadAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新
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

    <EntityRelationCanvas
      :entities="entities"
      :relations="relations"
      @create-edge="(payload) => openCreateDrawer(payload.source_entity_id, payload.target_entity_id)"
      @edit-relation="openEditDrawer"
    />

    <!-- 关系白名单列表 -->
    <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            实体关系白名单
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ relations.length }} 条</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">
            同一对实体可配置多条不同业务角色关系（如「托管于」与「发行于」），通过角色标签与触发词区分。
          </p>
        </div>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">源实体 → 目标实体</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">角色关系</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">基数 / 连接</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">角色触发词</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">逻辑关联键</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">时间对齐</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr
              v-for="relation in relations"
              :key="relation.relation_id"
              class="align-top hover:bg-slate-50/60"
            >
              <td class="min-w-[200px] px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-slate-800">
                    {{ relation.source_entity_name || entityName(relation.source_entity_id) }}
                  </span>
                  <span class="text-slate-300">→</span>
                  <span class="font-medium text-slate-800">
                    {{ relation.target_entity_name || entityName(relation.target_entity_id) }}
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-slate-400">
                  {{ relation.source_entity_id }} → {{ relation.target_entity_id }}
                </div>
              </td>
              <td class="min-w-[130px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ relation.relation_label }}</div>
                <div class="mt-0.5 font-mono text-[10px] text-slate-400">
                  {{ relation.relation_id }}
                </div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="rounded-full border px-2 py-0.5 font-mono text-[11px] font-semibold"
                  :class="cardinalityClass(relation.cardinality)"
                >
                  {{ relation.cardinality }}
                </span>
                <div class="mt-1 text-[11px] text-slate-500">{{ relation.join_type || 'LEFT' }}</div>
              </td>
              <td class="min-w-[160px] px-4 py-3">
                <div v-if="relation.trigger_keywords && relation.trigger_keywords.length" class="flex flex-wrap gap-1">
                  <span
                    v-for="word in relation.trigger_keywords"
                    :key="word"
                    class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600"
                  >
                    {{ word }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td class="min-w-[180px] px-4 py-3">
                <code class="inline-block rounded-lg border border-indigo-100 bg-indigo-50 px-2 py-1 font-mono text-[11px] text-indigo-700">
                  {{ joinKeysText(relation) }}
                </code>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-xs text-slate-600">
                {{ relation.time_align_mode || 'NONE' }}
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  type="button"
                  class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800"
                  @click="openEditDrawer(relation)"
                >
                  编辑
                </button>
                <button
                  type="button"
                  class="text-xs font-medium text-rose-500 hover:text-rose-700"
                  @click="deleteRelation(relation)"
                >
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="relations.length === 0">
              <td colspan="7" class="px-4 py-8 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无实体关系，可从画布拖拽连线或点击「新增实体关系」' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 侧边关系配置抽屉 -->
    <Transition name="drawer-slide">
      <div v-if="drawerOpen" class="fixed inset-0 z-40 flex justify-end">
        <div class="absolute inset-0 bg-slate-900/30 backdrop-blur-[1px]" @click="closeDrawer" />
        <aside class="relative z-50 flex h-full w-full max-w-[460px] flex-col border-l border-slate-200 bg-white shadow-2xl">
          <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-slate-900">
                {{ drawerMode === 'create' ? '新建实体关系' : '编辑实体关系' }}
              </h3>
              <p class="mt-1 text-xs leading-relaxed text-slate-500">
                配置基数、连接方式、业务角色简述、角色触发词与逻辑关联键配对。
              </p>
            </div>
            <button
              type="button"
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
              aria-label="关闭关系配置抽屉"
              @click="closeDrawer"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="custom-scrollbar min-h-0 flex-1 space-y-4 overflow-y-auto p-5">
            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">源实体 *</label>
                <select
                  v-model="form.source_entity_id"
                  class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                >
                  <option value="">请选择源实体</option>
                  <option
                    v-for="entity in entities"
                    :key="entity.entity_id"
                    :value="entity.entity_id"
                  >
                    {{ entity.entity_name }}（{{ entity.entity_id }}）
                  </option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">目标实体 *</label>
                <select
                  v-model="form.target_entity_id"
                  class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                >
                  <option value="">请选择目标实体</option>
                  <option
                    v-for="entity in entities"
                    :key="entity.entity_id"
                    :value="entity.entity_id"
                  >
                    {{ entity.entity_name }}（{{ entity.entity_id }}）
                  </option>
                </select>
              </div>
            </div>

            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">关系基数 *</label>
                <select
                  v-model="form.cardinality"
                  class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                >
                  <option v-for="card in CARDINALITIES" :key="card" :value="card">
                    {{ card }}
                  </option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">连接方式</label>
                <select
                  v-model="form.join_type"
                  class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                >
                  <option key="LEFT" value="LEFT">LEFT（左连接）</option>
                  <option key="INNER" value="INNER">INNER（内连接）</option>
                </select>
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                关系角色简述 *
              </label>
              <input
                v-model="form.relation_label"
                type="text"
                placeholder="例如：托管于 / 发行于 / 发生交易"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
              <div class="mt-1 text-[11px] text-slate-400">
                同一对实体可配置多条不同角色关系，例如「资管产品 → 机构主体」同时配置「托管于」与「发行于」。
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                角色触发词标签（Enter 或逗号分隔）
              </label>
              <div class="rounded-lg border border-slate-300 bg-white p-2 focus-within:border-blue-500 focus-within:ring-2 focus-within:ring-blue-500/20">
                <div v-if="form.trigger_keywords.length" class="mb-1.5 flex flex-wrap gap-1.5">
                  <span
                    v-for="word in form.trigger_keywords"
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
                  placeholder="输入角色触发词后回车，如：托管、托管行"
                  class="w-full bg-transparent text-xs text-slate-700 outline-none placeholder:text-slate-400"
                  @keydown="handleKeywordKeydown"
                />
              </div>
              <div class="mt-1 text-[11px] text-slate-400">
                已输入 {{ form.trigger_keywords.length }} 个触发词；角色词命中后优先路由到该关系。
              </div>
            </div>

            <div>
              <div class="mb-1 flex items-center justify-between">
                <label class="block text-xs font-medium text-slate-600">
                  逻辑关联键配对 *
                </label>
                <button
                  type="button"
                  class="rounded-lg border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                  @click="addJoinKeyRow"
                >
                  + 添加键对
                </button>
              </div>
              <div class="space-y-2">
                <div
                  v-for="(pair, index) in form.join_keys"
                  :key="index"
                  class="flex items-center gap-2"
                >
                  <input
                    v-model="pair.source_key"
                    type="text"
                    :placeholder="sourceEntity?.business_key_name || '源逻辑键'"
                    class="min-w-0 flex-1 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                  <span class="shrink-0 text-xs text-slate-400">=</span>
                  <input
                    v-model="pair.target_key"
                    type="text"
                    :placeholder="targetEntity?.business_key_name || '目标逻辑键'"
                    class="min-w-0 flex-1 rounded-lg border border-slate-300 px-2.5 py-1.5 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                  <button
                    type="button"
                    class="shrink-0 rounded-lg border border-slate-200 px-2 py-1 text-[11px] text-slate-400 transition hover:border-rose-200 hover:text-rose-600"
                    title="移除键对"
                    @click="removeJoinKeyRow(index)"
                  >
                    ×
                  </button>
                </div>
              </div>
            </div>

            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">时间对齐方式</label>
                <select
                  v-model="form.time_align_mode"
                  class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                >
                  <option
                    v-for="mode in TIME_ALIGN_MODES"
                    :key="mode.value"
                    :value="mode.value"
                  >
                    {{ mode.label }}
                  </option>
                </select>
              </div>
              <div class="flex items-end">
                <label class="flex h-[38px] items-center gap-2 text-sm text-slate-700">
                  <input
                    v-model="form.is_active"
                    type="checkbox"
                    class="h-4 w-4 rounded border-slate-300 accent-blue-600"
                  />
                  启用该实体关系
                </label>
              </div>
            </div>

            <div
              v-if="drawerMode === 'create' && samePairRelations.length > 0"
              class="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-800"
            >
              该实体对已存在 {{ samePairRelations.length }} 条关系：
              {{ samePairRelations.map((item) => item.relation_label).join('、') }}；
              可继续创建不同业务角色的平行连线。
            </div>

            <!-- 高级：物理列覆盖（可选） -->
            <div class="rounded-xl border border-slate-200">
              <button
                type="button"
                class="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left text-xs font-medium text-slate-600"
                @click="physicalOverrideOpen = !physicalOverrideOpen"
              >
                <span class="flex items-center gap-1.5">
                  <span>高级：物理列覆盖（可选）</span>
                  <span
                    v-if="physicalOverrideCount"
                    class="rounded-full border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700"
                  >
                    {{ physicalOverrideCount }} 组
                  </span>
                </span>
                <span class="text-slate-400">{{ physicalOverrideOpen ? '收起' : '展开' }}</span>
              </button>
              <div v-if="physicalOverrideOpen" class="space-y-3 border-t border-slate-100 px-3 py-3">
                <div class="rounded-lg border border-blue-100 bg-blue-50 px-3 py-2 text-[11px] leading-relaxed text-blue-800">
                  系统已按实体业务键自动派生同库物理关联；仅当底层存在异构列名时，才在此指定各数据源的物理列配对进行覆盖。
                </div>
                <div v-if="form.physical_overrides.length" class="space-y-2">
                  <div
                    v-for="(row, index) in form.physical_overrides"
                    :key="index"
                    class="rounded-xl border border-slate-200 bg-slate-50/70 p-2.5"
                  >
                    <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
                      <div>
                        <label class="mb-1 block text-[10px] font-medium text-slate-500">数据源 ID</label>
                        <input
                          v-model="row.datasource_id"
                          placeholder="例如 ds_default_pg"
                          class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 font-mono text-[11px] text-slate-700 focus:border-blue-500 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label class="mb-1 block text-[10px] font-medium text-slate-500">起点物理列</label>
                        <input
                          v-model="row.source_field"
                          :placeholder="preferredKeyFor(sourceEntity) || '源物理列'"
                          class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 font-mono text-[11px] text-slate-700 focus:border-blue-500 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label class="mb-1 block text-[10px] font-medium text-slate-500">终点物理列</label>
                        <input
                          v-model="row.target_field"
                          :placeholder="preferredKeyFor(targetEntity) || '目标物理列'"
                          class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 font-mono text-[11px] text-slate-700 focus:border-blue-500 focus:outline-none"
                        />
                      </div>
                    </div>
                    <div class="mt-1.5 flex justify-end">
                      <button
                        type="button"
                        class="text-[11px] text-rose-500 transition hover:text-rose-700"
                        @click="removePhysicalOverrideRow(index)"
                      >
                        移除该覆盖配对
                      </button>
                    </div>
                  </div>
                </div>
                <div v-else class="text-[11px] text-slate-400">
                  当前未配置物理列覆盖，系统将默认按实体业务键与逻辑关联键自动解析同库物理列。
                </div>
                <button
                  type="button"
                  class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
                  @click="addPhysicalOverrideRow"
                >
                  + 添加物理列覆盖配对
                </button>
              </div>
            </div>

            <div
              v-if="drawerError"
              class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
            >
              {{ drawerError }}
            </div>
          </div>

          <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 px-5 py-3.5">
            <button
              v-if="drawerMode === 'edit'"
              type="button"
              class="rounded-xl border border-rose-200 bg-white px-3.5 py-2 text-sm text-rose-600 hover:bg-rose-50"
              @click="
                () => {
                  const target = relations.find((item) => item.relation_id === editingRelationId)
                  if (target) void deleteRelation(target)
                }
              "
            >
              删除关系
            </button>
            <div class="ml-auto flex items-center gap-2">
              <button
                type="button"
                class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
                @click="closeDrawer"
              >
                取消
              </button>
              <button
                type="button"
                :disabled="drawerSaving"
                class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
                @click="saveRelation"
              >
                {{ drawerSaving ? '保存中…' : drawerMode === 'create' ? '保存关系' : '保存修改' }}
              </button>
            </div>
          </div>
        </aside>
      </div>
    </Transition>
  </section>
</template>

<style scoped>
.drawer-slide-enter-active,
.drawer-slide-leave-active {
  transition: opacity 0.16s ease;
}
.drawer-slide-enter-active aside,
.drawer-slide-leave-active aside {
  transition: transform 0.2s ease;
}
.drawer-slide-enter-from,
.drawer-slide-leave-to {
  opacity: 0;
}
.drawer-slide-enter-from aside,
.drawer-slide-leave-to aside {
  transform: translateX(100%);
}
</style>
