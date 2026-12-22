<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ChevronDown, ChevronRight, Layers, Plus, RefreshCw, X } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import CodeEditor from '@/components/CodeEditor.vue'
import SemanticFieldStudio from '@/components/SemanticFieldStudio.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  DictionaryRecord,
  DomainOut,
  EntityRecord,
  FieldGroupRecord,
  FieldPoolCreate,
  FieldPoolOut,
  FieldPoolUpdate,
  MappingOut,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

type TreeNodeKind = 'all' | 'domain' | 'entity' | 'group' | 'ungrouped'

interface TreeSelection {
  kind: TreeNodeKind
  domainId?: string
  entityId?: string
  groupId?: string
}

const pools = ref<FieldPoolOut[]>([])
const domains = ref<DomainOut[]>([])
const entities = ref<EntityRecord[]>([])
const objects = ref<DataObjectOut[]>([])
const mappings = ref<MappingOut[]>([])
const dictionaries = ref<DictionaryRecord[]>([])
const groupsByEntity = ref<Record<string, FieldGroupRecord[]>>({})
const loading = ref(false)
const hideJoinOnly = ref(true)
const selection = ref<TreeSelection>({ kind: 'all' })
const collapsedDomains = ref<Record<string, boolean>>({})
const collapsedEntities = ref<Record<string, boolean>>({})

const studioOpen = ref(false)
const studioObjectId = ref('')
const studioObjectName = ref('')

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
    const [poolData, domainData, objectData, entityData, dictData, mappingData] =
      await Promise.all([
        api.listPools(),
        api.listDomains(),
        api.listObjects(),
        api.listAssetEntities(true),
        api.listDictionaries(),
        api.listMappings(),
      ])
    pools.value = poolData
    domains.value = domainData
    objects.value = objectData
    entities.value = entityData
    dictionaries.value = dictData
    mappings.value = mappingData

    const groupEntries = await Promise.all(
      entityData.map(async (entity) => {
        try {
          const list = await api.listEntityFieldGroups(entity.entity_id)
          return [entity.entity_id, list] as const
        } catch {
          return [entity.entity_id, [] as FieldGroupRecord[]] as const
        }
      }),
    )
    const nextGroups: Record<string, FieldGroupRecord[]> = {}
    for (const [entityId, list] of groupEntries) nextGroups[entityId] = list
    groupsByEntity.value = nextGroups
    if (!studioObjectId.value || !objectData.some((obj) => obj.obj_id === studioObjectId.value)) {
      studioObjectId.value = objectData[0]?.obj_id || ''
    }
  } catch (error) {
    showToast(`加载语义字段失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

const entityMap = computed(() => {
  const map = new Map<string, EntityRecord>()
  for (const entity of entities.value) map.set(entity.entity_id, entity)
  return map
})

const domainMap = computed(() => {
  const map = new Map<string, DomainOut>()
  for (const domain of domains.value) map.set(domain.domain_id, domain)
  return map
})

const dictMap = computed(() => {
  const map = new Map<string, DictionaryRecord>()
  for (const dict of dictionaries.value) map.set(dict.dict_id, dict)
  return map
})

const groupEntityMap = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const [entityId, list] of Object.entries(groupsByEntity.value)) {
    for (const group of list) map[group.group_id] = entityId
  }
  return map
})

const groupMap = computed<Record<string, FieldGroupRecord>>(() => {
  const map: Record<string, FieldGroupRecord> = {}
  for (const list of Object.values(groupsByEntity.value)) {
    for (const group of list) map[group.group_id] = group
  }
  return map
})

const objectEntityMap = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  for (const entity of entities.value) {
    for (const binding of entity.bindings || []) {
      const objId = String(binding.object_id || '')
      if (objId && !map[objId]) map[objId] = entity.entity_id
    }
  }
  return map
})

const mappingsByPool = computed<Record<string, MappingOut[]>>(() => {
  const map: Record<string, MappingOut[]> = {}
  for (const mapping of mappings.value) {
    const bucket = map[mapping.pool_id] || []
    bucket.push(mapping)
    map[mapping.pool_id] = bucket
  }
  return map
})

function resolveEntityId(pool: FieldPoolOut): string {
  if (pool.entity_id) return pool.entity_id
  if (pool.group_id && groupEntityMap.value[pool.group_id]) {
    return groupEntityMap.value[pool.group_id]
  }
  const poolMappings = mappingsByPool.value[pool.pool_id] || []
  for (const mapping of poolMappings) {
    if (mapping.obj_id && objectEntityMap.value[mapping.obj_id]) {
      return objectEntityMap.value[mapping.obj_id]
    }
  }
  if (pool.owner_object_id && objectEntityMap.value[pool.owner_object_id]) {
    return objectEntityMap.value[pool.owner_object_id]
  }
  return ''
}

function resolveDomainId(pool: FieldPoolOut): string {
  const entityId = resolveEntityId(pool)
  const entity = entityId ? entityMap.value.get(entityId) : undefined
  return pool.domain_id || entity?.domain_id || 'dom_product'
}

/* ----------------------------- 左侧三级树：业务域 → 实体 → 字段分组 ----------------------------- */

interface TreeGroupNode {
  key: string
  kind: 'group' | 'ungrouped'
  group_id?: string
  label: string
  count: number
}

interface TreeEntityNode {
  entity_id: string
  entity_name: string
  count: number
  groups: TreeGroupNode[]
}

interface TreeDomainNode {
  domain_id: string
  domain_name: string
  count: number
  entities: TreeEntityNode[]
}

const treeDomains = computed<TreeDomainNode[]>(() => {
  const domainNodes = new Map<string, TreeDomainNode>()
  const ensureDomain = (domainId: string): TreeDomainNode => {
    const existing = domainNodes.get(domainId)
    if (existing) return existing
    const meta = domainMap.value.get(domainId)
    const node: TreeDomainNode = {
      domain_id: domainId,
      domain_name: meta?.domain_name || (domainId === '__unassigned__' ? '未归属业务域' : domainId),
      count: 0,
      entities: [],
    }
    domainNodes.set(domainId, node)
    return node
  }
  for (const domain of domains.value) ensureDomain(domain.domain_id)

  const entityPoolBuckets = new Map<string, FieldPoolOut[]>()
  for (const pool of pools.value) {
    const entityId = resolveEntityId(pool) || '__unassigned_entity__'
    const bucket = entityPoolBuckets.get(entityId) || []
    bucket.push(pool)
    entityPoolBuckets.set(entityId, bucket)
  }

  const entityIds = new Set<string>([
    ...entities.value.map((entity) => entity.entity_id),
    ...entityPoolBuckets.keys(),
  ])
  for (const entityId of entityIds) {
    const entity = entityMap.value.get(entityId)
    const entityPools = entityPoolBuckets.get(entityId) || []
    if (!entity && !entityPools.length) continue
    const domainId =
      entity?.domain_id || (entityPools[0] ? resolveDomainId(entityPools[0]) : '__unassigned__')
    const domainNode = ensureDomain(domainId || '__unassigned__')
    const entityGroups =
      entityId === '__unassigned_entity__' ? [] : groupsByEntity.value[entityId] || []
    const groupNodes: TreeGroupNode[] = entityGroups.map((group) => ({
      key: `${entityId}-${group.group_id}`,
      kind: 'group',
      group_id: group.group_id,
      label: group.group_name,
      count: entityPools.filter((pool) => pool.group_id === group.group_id).length,
    }))
    const ungroupedCount = entityPools.filter((pool) => !pool.group_id).length
    groupNodes.push({
      key: `${entityId}-__ungrouped__`,
      kind: 'ungrouped',
      label: '未分组',
      count: ungroupedCount,
    })
    const entityNode: TreeEntityNode = {
      entity_id: entityId,
      entity_name: entityId === '__unassigned_entity__' ? '未归属实体' : entity?.entity_name || entityId,
      count: entityPools.length,
      groups: groupNodes,
    }
    domainNode.entities.push(entityNode)
    domainNode.count += entityPools.length
  }
  return Array.from(domainNodes.values()).filter(
    (domain) =>
      domain.entities.length > 0 ||
      domains.value.some((d) => d.domain_id === domain.domain_id),
  )
})

function isDomainCollapsed(domainId: string): boolean {
  return Boolean(collapsedDomains.value[domainId])
}

function isEntityCollapsed(entityId: string): boolean {
  return Boolean(collapsedEntities.value[entityId])
}

function selectNode(node: TreeSelection): void {
  selection.value = node
}

function isTreeNodeActive(
  kind: TreeNodeKind,
  domainId?: string,
  entityId?: string,
  groupId?: string,
): boolean {
  const current = selection.value
  if (current.kind !== kind) return false
  if (kind === 'all') return true
  if (kind === 'domain') return current.domainId === domainId
  if (kind === 'entity') return current.entityId === entityId
  if (kind === 'group' || kind === 'ungrouped') {
    return current.entityId === entityId && (current.groupId || '') === (groupId || '')
  }
  return false
}

/* ----------------------------- 右侧列表：分组与过滤 ----------------------------- */

const CATEGORY_ORDER = ['主体标识', '维度', '时间', '指标与公式'] as const
type PoolCategory = (typeof CATEGORY_ORDER)[number]

function poolCategory(pool: FieldPoolOut): PoolCategory {
  if (pool.pool_kind === 'FORMULA') return '指标与公式'
  if (pool.is_time_axis || String(pool.data_type || '').toUpperCase() === 'DATE') return '时间'
  const entityId = resolveEntityId(pool)
  const entity = entityId ? entityMap.value.get(entityId) : undefined
  const name = String(pool.pool_name || '')
  if (
    pool.entity_index_key ||
    (entity?.business_key_name &&
      (name === entity.business_key_name ||
        name.includes(entity.business_key_name) ||
        entity.business_key_name.includes(name))) ||
    (/代码|编码|编号|标识/.test(name) && String(pool.data_type || '').toUpperCase() === 'STRING')
  ) {
    return '主体标识'
  }
  if (String(pool.data_type || '').toUpperCase() === 'NUMBER') return '指标与公式'
  return '维度'
}

const filteredPools = computed(() => {
  const current = selection.value
  return pools.value.filter((pool) => {
    if (hideJoinOnly.value && pool.is_join_only) return false
    const entityId = resolveEntityId(pool)
    const domainId = resolveDomainId(pool)
    if (current.kind === 'all') return true
    if (current.kind === 'domain') return domainId === current.domainId
    if (current.kind === 'entity') return entityId === current.entityId
    if (current.kind === 'group') {
      return entityId === current.entityId && pool.group_id === current.groupId
    }
    if (current.kind === 'ungrouped') {
      return entityId === current.entityId && !pool.group_id
    }
    return true
  })
})

const groupedPools = computed(() => {
  const buckets: Record<string, FieldPoolOut[]> = {
    主体标识: [],
    维度: [],
    时间: [],
    指标与公式: [],
  }
  for (const pool of filteredPools.value) buckets[poolCategory(pool)].push(pool)
  return CATEGORY_ORDER.map((name) => ({ name, pools: buckets[name] })).filter(
    (group) => group.pools.length > 0,
  )
})

const formulaCount = computed(
  () => pools.value.filter((pool) => pool.pool_kind === 'FORMULA').length,
)
const joinOnlyCount = computed(() => pools.value.filter((pool) => pool.is_join_only).length)
const hiddenJoinOnlyCount = computed(
  () => pools.value.filter((pool) => pool.is_join_only).length,
)

const selectionLabel = computed(() => {
  const current = selection.value
  if (current.kind === 'all') return '全部语义字段'
  if (current.kind === 'domain') {
    return `业务域：${domainMap.value.get(current.domainId || '')?.domain_name || current.domainId}`
  }
  if (current.kind === 'entity') {
    return `业务实体：${entityMap.value.get(current.entityId || '')?.entity_name || current.entityId}`
  }
  if (current.kind === 'group') {
    return `字段分组：${groupMap.value[current.groupId || '']?.group_name || current.groupId}`
  }
  return `未分组：${entityMap.value.get(current.entityId || '')?.entity_name || current.entityId}`
})

/* ----------------------------- 编辑抽屉与映射管理 ----------------------------- */

const drawer = reactive({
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
    group_id: '',
    dict_id: '',
    column_comment: '',
    scope_type: 'SHARED_POOL',
    owner_object_id: '',
    ai_visible: true,
    is_join_only: false,
  },
})

const mappingForm = reactive({
  obj_id: '',
  field_name: '',
  is_primary: false,
  saving: false,
})

const drawerGroups = computed(() =>
  drawer.form.entity_id ? groupsByEntity.value[drawer.form.entity_id] || [] : [],
)

const drawerMappings = computed(() => {
  if (drawer.mode !== 'edit' || !drawer.form.pool_id) return []
  return mappingsByPool.value[drawer.form.pool_id] || []
})

const depPoolOptions = computed(() =>
  pools.value.filter((pool) => pool.pool_id !== drawer.form.pool_id),
)

function toggleFormulaDep(poolId: string): void {
  const index = drawer.form.formula_deps.indexOf(poolId)
  if (index >= 0) drawer.form.formula_deps.splice(index, 1)
  else drawer.form.formula_deps.push(poolId)
}

function openDrawer(pool?: FieldPoolOut): void {
  drawer.error = ''
  drawer.form.formula_deps = []
  mappingForm.obj_id = objects.value[0]?.obj_id || ''
  mappingForm.field_name = ''
  mappingForm.is_primary = false
  if (pool) {
    drawer.mode = 'edit'
    drawer.form.pool_id = pool.pool_id
    drawer.form.pool_name = pool.pool_name
    drawer.form.pool_desc = pool.pool_desc || ''
    drawer.form.data_type = pool.data_type || 'STRING'
    drawer.form.unit = pool.unit || ''
    drawer.form.lock_level = pool.lock_level || 'SOFT'
    drawer.form.is_time_axis = Boolean(pool.is_time_axis)
    drawer.form.synonyms_text = (pool.synonyms || []).join(', ')
    drawer.form.enum_values_text = pool.enum_values
      ? JSON.stringify(pool.enum_values, null, 2)
      : ''
    drawer.form.status = pool.status || 'ACTIVE'
    drawer.form.domain_id = pool.domain_id || resolveDomainId(pool) || 'dom_product'
    drawer.form.pool_kind = pool.pool_kind || 'BASE'
    drawer.form.formula_expr = pool.formula_expr || ''
    drawer.form.formula_deps = [...(pool.formula_deps || [])]
    drawer.form.additivity = pool.additivity || 'ADDITIVE'
    drawer.form.entity_index_key = pool.entity_index_key || ''
    drawer.form.entity_id = pool.entity_id || ''
    drawer.form.group_id = pool.group_id || ''
    drawer.form.dict_id = pool.dict_id || ''
    drawer.form.column_comment = pool.column_comment || ''
    drawer.form.scope_type = pool.scope_type || 'SHARED_POOL'
    drawer.form.owner_object_id = pool.owner_object_id || ''
    drawer.form.ai_visible = Boolean(pool.ai_visible)
    drawer.form.is_join_only = Boolean(pool.is_join_only)
  } else {
    drawer.mode = 'create'
    const currentEntityId =
      selection.value.kind === 'entity' ||
      selection.value.kind === 'group' ||
      selection.value.kind === 'ungrouped'
        ? selection.value.entityId || ''
        : ''
    drawer.form.pool_id = ''
    drawer.form.pool_name = ''
    drawer.form.pool_desc = ''
    drawer.form.data_type = 'STRING'
    drawer.form.unit = ''
    drawer.form.lock_level = 'SOFT'
    drawer.form.is_time_axis = false
    drawer.form.synonyms_text = ''
    drawer.form.enum_values_text = ''
    drawer.form.status = 'ACTIVE'
    drawer.form.domain_id =
      selection.value.domainId ||
      entityMap.value.get(currentEntityId)?.domain_id ||
      domains.value[0]?.domain_id ||
      'dom_product'
    drawer.form.pool_kind = 'BASE'
    drawer.form.formula_expr = ''
    drawer.form.formula_deps = []
    drawer.form.additivity = 'ADDITIVE'
    drawer.form.entity_index_key = ''
    drawer.form.entity_id = currentEntityId
    drawer.form.group_id =
      selection.value.kind === 'group' ? selection.value.groupId || '' : ''
    drawer.form.dict_id = ''
    drawer.form.column_comment = ''
    drawer.form.scope_type = 'SHARED_POOL'
    drawer.form.owner_object_id = ''
    drawer.form.ai_visible = true
    drawer.form.is_join_only = false
  }
  drawer.open = true
}

async function savePool(): Promise<void> {
  if (drawer.saving) return
  drawer.error = ''
  const poolId = drawer.form.pool_id.trim()
  const poolName = drawer.form.pool_name.trim()
  if (!poolId) {
    drawer.error = '语义字段 ID 不能为空'
    return
  }
  if (!poolName) {
    drawer.error = '语义字段名称不能为空'
    return
  }
  let enumValues: Record<string, unknown> | null = null
  try {
    enumValues = parseEnumValues(drawer.form.enum_values_text)
  } catch (error) {
    drawer.error = errorMessage(error)
    return
  }
  const isFormula = drawer.form.pool_kind === 'FORMULA'
  const commonFields = {
    pool_name: poolName,
    pool_desc: drawer.form.pool_desc.trim(),
    data_type: drawer.form.data_type,
    unit: drawer.form.unit.trim() || null,
    lock_level: drawer.form.lock_level,
    is_time_axis: drawer.form.is_time_axis,
    synonyms: parseSynonyms(drawer.form.synonyms_text),
    enum_values: enumValues,
    status: drawer.form.status,
    domain_id: drawer.form.domain_id || 'dom_product',
    pool_kind: drawer.form.pool_kind,
    formula_expr: isFormula ? drawer.form.formula_expr.trim() : null,
    formula_deps: isFormula ? [...drawer.form.formula_deps] : [],
    additivity: drawer.form.additivity,
    entity_index_key: drawer.form.entity_index_key || null,
    column_comment: drawer.form.column_comment,
    entity_id: drawer.form.entity_id || null,
    group_id: drawer.form.group_id || null,
    dict_id: drawer.form.dict_id || null,
    ai_visible: drawer.form.ai_visible,
    is_join_only: drawer.form.is_join_only,
  }
  drawer.saving = true
  try {
    if (drawer.mode === 'create') {
      const payload: FieldPoolCreate = {
        pool_id: poolId,
        ...commonFields,
        masking_rule: 'NONE',
        unmask_roles: [],
        scope_type: drawer.form.scope_type || 'SHARED_POOL',
        owner_object_id:
          drawer.form.scope_type === 'LOCAL_FIELD'
            ? drawer.form.owner_object_id || null
            : null,
      }
      await api.createPool(payload)
      showToast(`语义字段「${poolName}」已创建`)
    } else {
      const payload: FieldPoolUpdate = {
        ...commonFields,
        scope_type: drawer.form.scope_type || 'SHARED_POOL',
        owner_object_id:
          drawer.form.scope_type === 'LOCAL_FIELD'
            ? drawer.form.owner_object_id || null
            : null,
      }
      await api.updatePool(poolId, payload)
      showToast(`语义字段「${poolName}」已更新`)
    }
    drawer.open = false
    await loadAll()
  } catch (error) {
    drawer.error = errorMessage(error)
  } finally {
    drawer.saving = false
  }
}

async function toggleFlag(pool: FieldPoolOut, field: 'ai_visible' | 'is_join_only'): Promise<void> {
  try {
    if (field === 'ai_visible') {
      await api.updatePool(pool.pool_id, { ai_visible: !pool.ai_visible })
      showToast(`${pool.pool_name} 已${!pool.ai_visible ? '开启' : '关闭'} AI 可见`)
    } else {
      const next = !pool.is_join_only
      await api.updatePool(pool.pool_id, { is_join_only: next })
      showToast(
        `${pool.pool_name} 已${next ? '标记为仅关联外键（不进 AI 召回）' : '取消仅关联外键标记'}`,
      )
    }
    await loadAll()
  } catch (error) {
    showToast(`更新语义字段开关失败：${errorMessage(error)}`, 'error')
  }
}

async function addMapping(): Promise<void> {
  if (!drawer.form.pool_id || mappingForm.saving) return
  const objId = mappingForm.obj_id
  const fieldName = mappingForm.field_name.trim()
  if (!objId || !fieldName) {
    showToast('请选择物理数据对象并填写物理列名', 'error')
    return
  }
  mappingForm.saving = true
  try {
    await api.createMapping({
      pool_id: drawer.form.pool_id,
      obj_id: objId,
      field_name: fieldName,
      is_primary: mappingForm.is_primary,
    })
    showToast(mappingForm.is_primary ? '主映射已创建' : '同实体副映射已创建')
    mappingForm.field_name = ''
    mappingForm.is_primary = false
    await loadAll()
  } catch (error) {
    showToast(`创建映射失败：${errorMessage(error)}`, 'error')
  } finally {
    mappingForm.saving = false
  }
}

async function removeMapping(mapping: MappingOut): Promise<void> {
  if (!window.confirm(`确认删除映射 ${mapping.obj_name || mapping.obj_id}.${mapping.field_name}？`)) return
  try {
    await api.deleteMapping(mapping.mapping_id)
    showToast('映射已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除映射失败：${errorMessage(error)}`, 'error')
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

function openStudio(): void {
  const objectId = studioObjectId.value
  if (!objectId) {
    showToast('请先选择要配置的数据对象', 'error')
    return
  }
  studioObjectName.value =
    objects.value.find((obj) => obj.obj_id === objectId)?.obj_name || objectId
  studioOpen.value = true
}

function mappingTargetLabel(mapping: MappingOut): string {
  return `${mapping.obj_name || mapping.obj_id}.${mapping.field_name}`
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
      title="语义字段与公式"
      description="以“业务域 → 业务实体 → 字段分组”三级树组织语义字段，统一维护主/副映射、衍生公式、字典绑定与 AI 可见性/仅关联外键标记，为 AI 召回与确定性 SQL 编译提供干净字段供给。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        语义字段 <span class="font-semibold text-slate-900">{{ pools.length }}</span>
      </span>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        公式 <span class="font-semibold text-slate-900">{{ formulaCount }}</span>
      </span>
      <span class="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs text-amber-700">
        仅关联外键 <span class="font-semibold">{{ joinOnlyCount }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openDrawer()"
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
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="guideOpen = true"
      >
        📖 建模指南
      </button>
    </PageHeader>
    <ModelingGuideDrawer :open="guideOpen" @close="guideOpen = false" />

    <div class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-slate-200 bg-white px-4 py-2.5 shadow-card">
      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="font-medium text-slate-700">当前筛选：</span>
        <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 font-medium text-blue-700">
          {{ selectionLabel }}
        </span>
        <span class="text-slate-500">命中 {{ filteredPools.length }} / {{ pools.length }} 个语义字段</span>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <label class="inline-flex items-center gap-1.5 text-xs text-slate-600">
          <input
            v-model="hideJoinOnly"
            type="checkbox"
            class="h-3.5 w-3.5 rounded border-slate-300 accent-blue-600"
          />
          隐藏仅关联列
          <span class="text-[11px] text-slate-400">（已隔离 {{ hiddenJoinOnlyCount }} 个）</span>
        </label>
        <select
          v-model="studioObjectId"
          class="max-w-[220px] rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
        >
          <option value="">选择物理对象导入</option>
          <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
            {{ obj.obj_name }}（{{ obj.obj_id }}）
          </option>
        </select>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
          @click="openStudio"
        >
          <Layers class="h-3.5 w-3.5" />
          物理对象一键导入配置台
        </button>
      </div>
    </div>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-[280px_minmax(0,1fr)]">
      <!-- 左侧树形导航：业务域 → 业务实体 → 字段分组 -->
      <aside class="rounded-2xl border border-slate-200 bg-white p-3 shadow-card lg:sticky lg:top-2 lg:max-h-[calc(100vh-140px)] lg:self-start lg:overflow-y-auto">
        <div class="mb-2 flex items-center justify-between px-1">
          <span class="text-xs font-semibold uppercase tracking-wider text-slate-400">域 → 实体 → 分组</span>
          <button
            type="button"
            class="text-[11px] font-medium text-blue-600 hover:underline"
            @click="selectNode({ kind: 'all' })"
          >
            全部
          </button>
        </div>

        <button
          type="button"
          class="mb-2 flex w-full items-center justify-between rounded-xl border px-2.5 py-2 text-xs font-medium transition"
          :class="
            isTreeNodeActive('all')
              ? 'border-blue-200 bg-blue-50 text-blue-700'
              : 'border-transparent text-slate-600 hover:bg-slate-50'
          "
          @click="selectNode({ kind: 'all' })"
        >
          <span>全部语义字段</span>
          <span class="rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">{{ pools.length }}</span>
        </button>

        <div class="space-y-1">
          <div v-for="domain in treeDomains" :key="domain.domain_id">
            <div class="flex items-center gap-1 rounded-lg pr-1 hover:bg-slate-50">
              <button
                type="button"
                class="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                :aria-label="`切换业务域 ${domain.domain_name}`"
                @click="collapsedDomains[domain.domain_id] = !isDomainCollapsed(domain.domain_id)"
              >
                <ChevronDown v-if="!isDomainCollapsed(domain.domain_id)" class="h-3.5 w-3.5" />
                <ChevronRight v-else class="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                class="flex min-w-0 flex-1 items-center justify-between rounded-lg px-1.5 py-1.5 text-left text-xs font-semibold transition"
                :class="
                  isTreeNodeActive('domain', domain.domain_id)
                    ? 'bg-blue-50 text-blue-700'
                    : 'text-slate-600 hover:text-slate-900'
                "
                @click="selectNode({ kind: 'domain', domainId: domain.domain_id })"
              >
                <span class="truncate">{{ domain.domain_name }}</span>
                <span class="ml-1 shrink-0 rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-normal text-slate-500">
                  {{ domain.count }}
                </span>
              </button>
            </div>

            <div v-show="!isDomainCollapsed(domain.domain_id)" class="ml-4 space-y-0.5 border-l border-slate-100 pl-2">
              <div v-for="entity in domain.entities" :key="entity.entity_id">
                <div class="flex items-center gap-1 rounded-lg pr-1 hover:bg-slate-50">
                  <button
                    type="button"
                    class="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                    :aria-label="`切换业务实体 ${entity.entity_name}`"
                    @click="collapsedEntities[entity.entity_id] = !isEntityCollapsed(entity.entity_id)"
                  >
                    <ChevronDown v-if="!isEntityCollapsed(entity.entity_id)" class="h-3 w-3" />
                    <ChevronRight v-else class="h-3 w-3" />
                  </button>
                  <button
                    type="button"
                    class="flex min-w-0 flex-1 items-center justify-between rounded-lg px-1.5 py-1 text-left text-xs transition"
                    :class="
                      isTreeNodeActive('entity', undefined, entity.entity_id)
                        ? 'bg-blue-50 font-medium text-blue-700'
                        : 'text-slate-600 hover:text-slate-900'
                    "
                    @click="selectNode({ kind: 'entity', domainId: domain.domain_id, entityId: entity.entity_id })"
                  >
                    <span class="truncate">{{ entity.entity_name }}</span>
                    <span class="ml-1 shrink-0 rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                      {{ entity.count }}
                    </span>
                  </button>
                </div>
                <div v-show="!isEntityCollapsed(entity.entity_id)" class="ml-4 space-y-0.5 border-l border-slate-100 pl-2">
                  <button
                    v-for="group in entity.groups"
                    :key="group.key"
                    type="button"
                    class="flex w-full items-center justify-between rounded-lg px-2 py-1 text-left text-[11px] transition"
                    :class="
                      group.kind === 'group'
                        ? isTreeNodeActive('group', undefined, entity.entity_id, group.group_id)
                          ? 'bg-blue-50 font-medium text-blue-700'
                          : 'text-slate-600 hover:text-slate-900'
                        : isTreeNodeActive('ungrouped', undefined, entity.entity_id)
                          ? 'bg-blue-50 font-medium text-blue-700'
                          : 'text-slate-500 hover:text-slate-900'
                    "
                    @click="
                      selectNode(
                        group.kind === 'group'
                          ? {
                              kind: 'group',
                              domainId: domain.domain_id,
                              entityId: entity.entity_id,
                              groupId: group.group_id,
                            }
                          : { kind: 'ungrouped', domainId: domain.domain_id, entityId: entity.entity_id },
                      )
                    "
                  >
                    <span class="truncate">{{ group.label }}</span>
                    <span class="ml-1 shrink-0 rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500">
                      {{ group.count }}
                    </span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </aside>

      <!-- 右侧列表：按主体标识 / 维度 / 时间 / 指标与公式分组 -->
      <div class="min-w-0 space-y-3">
        <div
          v-if="loading && pools.length === 0"
          class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400"
        >
          正在加载语义字段…
        </div>
        <div
          v-else-if="groupedPools.length === 0"
          class="rounded-2xl border border-dashed border-slate-300 bg-white p-10 text-center text-sm text-slate-400"
        >
          当前筛选条件下暂无语义字段
        </div>

        <template v-else>
          <div v-for="category in groupedPools" :key="category.name" class="space-y-2">
            <div class="flex items-center gap-2 px-1">
              <span class="text-xs font-semibold text-slate-600">{{ category.name }}</span>
              <span class="rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-500">
                {{ category.pools.length }}
              </span>
              <div class="h-px flex-1 bg-slate-200" />
            </div>
            <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
              <div class="custom-scrollbar overflow-x-auto">
                <table class="min-w-full text-sm">
                  <thead class="bg-slate-50 text-slate-600">
                    <tr>
                      <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">语义字段</th>
                      <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">归属 / 分组</th>
                      <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">物理映射</th>
                      <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">字典 / 口径</th>
                      <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">AI 可见 / JOIN_ONLY</th>
                      <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-slate-100">
                    <tr
                      v-for="pool in category.pools"
                      :key="pool.pool_id"
                      class="align-top hover:bg-slate-50/60"
                    >
                      <td class="min-w-[220px] px-4 py-3">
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
                            {{ pool.pool_kind === 'FORMULA' ? '衍生公式' : '基础' }}
                          </span>
                          <span
                            v-if="pool.is_join_only"
                            class="rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700"
                          >
                            仅关联外键
                          </span>
                        </div>
                        <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ pool.pool_id }}</div>
                        <div v-if="pool.pool_desc" class="mt-1 max-w-xs text-[11px] leading-relaxed text-slate-500">
                          {{ pool.pool_desc }}
                        </div>
                        <div
                          v-if="pool.pool_kind === 'FORMULA' && pool.formula_expr"
                          class="mt-1 rounded-md border border-indigo-100 bg-indigo-50 px-2 py-1 font-mono text-[10px] text-indigo-700"
                        >
                          {{ pool.formula_expr }}
                        </div>
                      </td>
                      <td class="min-w-[170px] px-4 py-3 text-xs">
                        <div class="font-medium text-slate-700">
                          {{ entityMap.get(resolveEntityId(pool))?.entity_name || '未归属实体' }}
                        </div>
                        <div class="mt-0.5 text-[11px] text-slate-500">
                          {{ domainMap.get(resolveDomainId(pool))?.domain_name || resolveDomainId(pool) }}
                        </div>
                        <div class="mt-1 inline-flex rounded-full border border-violet-100 bg-violet-50 px-2 py-0.5 text-[10px] text-violet-700">
                          {{ groupMap[pool.group_id || '']?.group_name || '未分组' }}
                        </div>
                      </td>
                      <td class="min-w-[220px] px-4 py-3">
                        <div v-if="(mappingsByPool[pool.pool_id] || []).length" class="space-y-1">
                          <div
                            v-for="mapping in mappingsByPool[pool.pool_id] || []"
                            :key="mapping.mapping_id"
                            class="flex items-center gap-1.5"
                          >
                            <span
                              class="rounded border px-1.5 py-0.5 text-[10px] font-medium"
                              :class="
                                mapping.is_primary
                                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                                  : 'border-slate-200 bg-slate-100 text-slate-600'
                              "
                            >
                              {{ mapping.is_primary ? '主映射' : '副映射' }}
                            </span>
                            <code class="truncate font-mono text-[11px] text-slate-600">
                              {{ mappingTargetLabel(mapping) }}
                            </code>
                          </div>
                        </div>
                        <span v-else class="text-[11px] text-rose-500">缺少物理映射</span>
                      </td>
                      <td class="min-w-[180px] px-4 py-3 text-xs">
                        <div class="flex flex-wrap items-center gap-1">
                          <span
                            class="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] font-medium text-slate-600"
                          >
                            {{ pool.lock_level }} · {{ additivityLabel(pool.additivity) }}
                          </span>
                          <span
                            v-if="pool.dict_id"
                            class="rounded border border-teal-200 bg-teal-50 px-1.5 py-0.5 text-[10px] text-teal-700"
                          >
                            字典：{{ dictMap.get(pool.dict_id)?.dict_name || pool.dict_id }}
                          </span>
                        </div>
                        <div v-if="(pool.synonyms || []).length" class="mt-1 flex flex-wrap gap-1">
                          <span
                            v-for="syn in pool.synonyms"
                            :key="syn"
                            class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-600"
                          >
                            {{ syn }}
                          </span>
                        </div>
                        <div v-if="pool.enum_values" class="mt-1 truncate text-[10px] text-indigo-600">
                          {{ formatEnumDict(pool.enum_values) }}
                        </div>
                      </td>
                      <td class="min-w-[180px] px-4 py-3">
                        <div class="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            class="rounded-full border px-2 py-0.5 text-[10px] font-medium transition"
                            :class="
                              pool.ai_visible
                                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                                : 'border-slate-200 bg-slate-100 text-slate-500'
                            "
                            :title="pool.ai_visible ? '点击关闭 AI 可见' : '点击开启 AI 可见'"
                            @click="toggleFlag(pool, 'ai_visible')"
                          >
                            AI可见 {{ pool.ai_visible ? 'ON' : 'OFF' }}
                          </button>
                          <button
                            type="button"
                            class="rounded-full border px-2 py-0.5 text-[10px] font-medium transition"
                            :class="
                              pool.is_join_only
                                ? 'border-amber-200 bg-amber-50 text-amber-700'
                                : 'border-slate-200 bg-slate-100 text-slate-500'
                            "
                            :title="pool.is_join_only ? '点击取消仅关联外键标记' : '点击标记为仅关联外键（不进 AI 召回）'"
                            @click="toggleFlag(pool, 'is_join_only')"
                          >
                            JOIN_ONLY {{ pool.is_join_only ? 'ON' : 'OFF' }}
                          </button>
                        </div>
                      </td>
                      <td class="whitespace-nowrap px-4 py-3 text-right">
                        <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openDrawer(pool)">
                          编辑
                        </button>
                        <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deletePool(pool)">
                          删除
                        </button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </template>
      </div>
    </div>

    <!-- 右侧语义字段编辑抽屉 -->
    <Transition name="drawer-slide">
      <div v-if="drawer.open" class="fixed inset-0 z-40 flex justify-end">
        <div class="absolute inset-0 bg-slate-900/30 backdrop-blur-[1px]" @click="drawer.open = false" />
        <aside class="relative z-50 flex h-full w-full max-w-[560px] flex-col border-l border-slate-200 bg-white shadow-2xl">
          <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
            <div>
              <h3 class="text-base font-semibold text-slate-900">
                {{ drawer.mode === 'create' ? '新增语义字段' : `编辑语义字段 · ${drawer.form.pool_name || drawer.form.pool_id}` }}
              </h3>
              <p class="mt-1 text-xs text-slate-500">
                维护字段语义、主/副映射、字典绑定、分组归属与 AI 可见性 / 仅关联外键开关。
              </p>
            </div>
            <button
              type="button"
              class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
              aria-label="关闭语义字段编辑抽屉"
              @click="drawer.open = false"
            >
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="custom-scrollbar min-h-0 flex-1 space-y-4 overflow-y-auto p-5">
            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">语义字段 ID *</label>
                <input
                  v-model="drawer.form.pool_id"
                  :disabled="drawer.mode === 'edit'"
                  placeholder="例如 pool_aum"
                  class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
                />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">语义字段名称 *</label>
                <input
                  v-model="drawer.form.pool_name"
                  placeholder="例如 资产规模"
                  class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
                />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">数据类型</label>
                <select v-model="drawer.form.data_type" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none">
                  <option value="STRING">STRING</option>
                  <option value="NUMBER">NUMBER</option>
                  <option value="DATE">DATE</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">单位</label>
                <input v-model="drawer.form.unit" placeholder="例如 元 / % / 份" class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none" />
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
                <select v-model="drawer.form.domain_id" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none">
                  <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                    {{ domain.domain_name }}（{{ domain.domain_id }}）
                  </option>
                  <option v-if="!domains.some((d) => d.domain_id === drawer.form.domain_id)" :value="drawer.form.domain_id">
                    {{ drawer.form.domain_id || 'dom_product' }}
                  </option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">所属业务实体</label>
                <select v-model="drawer.form.entity_id" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none">
                  <option value="">不绑定实体</option>
                  <option v-for="entity in entities" :key="entity.entity_id" :value="entity.entity_id">
                    {{ entity.entity_name }}（{{ entity.entity_id }}）
                  </option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">字段分组（业务主题面）</label>
                <select v-model="drawer.form.group_id" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none">
                  <option value="">未分组</option>
                  <option v-for="group in drawerGroups" :key="group.group_id" :value="group.group_id">
                    {{ group.group_name }}（{{ group.group_id }}）
                  </option>
                </select>
                <div class="mt-1 text-[10px] text-slate-400">分组仅用于业务分类与 AI 主题召回，不参与连线。</div>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">标准字典绑定</label>
                <select v-model="drawer.form.dict_id" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none">
                  <option value="">不绑定标准字典</option>
                  <option v-for="dict in dictionaries" :key="dict.dict_id" :value="dict.dict_id">
                    {{ dict.dict_name }}（{{ dict.dict_id }}）
                  </option>
                </select>
              </div>
            </div>

            <div class="grid grid-cols-1 gap-3 rounded-xl border border-slate-100 bg-slate-50/70 p-3 sm:grid-cols-2">
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">口径锁级别</label>
                <select v-model="drawer.form.lock_level" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="SOFT">SOFT（允许单表降级）</option>
                  <option value="HARD">HARD（强绑定主映射对象）</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">语义字段类型</label>
                <select v-model="drawer.form.pool_kind" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="BASE">基础语义字段（BASE）</option>
                  <option value="FORMULA">衍生公式（FORMULA）</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">可加性</label>
                <select v-model="drawer.form.additivity" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="ADDITIVE">完全可加</option>
                  <option value="SEMI_ADDITIVE_LAST">时点半可加（期末时点）</option>
                  <option value="SEMI_ADDITIVE_AVG">时点平均</option>
                  <option value="NON_ADDITIVE">不可加</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
                <select v-model="drawer.form.status" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="ACTIVE">ACTIVE</option>
                  <option value="INACTIVE">INACTIVE</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">作用域</label>
                <select v-model="drawer.form.scope_type" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="SHARED_POOL">共享语义字段</option>
                  <option value="LOCAL_FIELD">单表语义字段</option>
                </select>
              </div>
              <div>
                <label class="mb-1 block text-xs font-medium text-slate-600">所属物理数据对象（单表字段）</label>
                <select v-model="drawer.form.owner_object_id" class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">
                  <option value="">不指定</option>
                  <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                    {{ obj.obj_name }}（{{ obj.obj_id }}）
                  </option>
                </select>
              </div>
            </div>

            <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label class="flex items-center justify-between gap-2 rounded-xl border border-emerald-200 bg-emerald-50/70 px-3 py-2 text-xs text-emerald-800">
                <span>AI 可见（ai_visible）</span>
                <input v-model="drawer.form.ai_visible" type="checkbox" class="h-4 w-4 rounded border-slate-300 accent-emerald-600" />
              </label>
              <label class="flex items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-2 text-xs text-amber-800">
                <span>仅关联外键（is_join_only，不进 AI 召回）</span>
                <input v-model="drawer.form.is_join_only" type="checkbox" class="h-4 w-4 rounded border-slate-300 accent-amber-600" />
              </label>
            </div>

            <div v-if="drawer.form.pool_kind === 'FORMULA'" class="space-y-3 rounded-xl border border-indigo-100 bg-indigo-50/60 p-3">
              <div>
                <label class="mb-1 block text-xs font-medium text-indigo-800">公式表达式 *</label>
                <CodeEditor
                  v-model="drawer.form.formula_expr"
                  lang="sql"
                  placeholder="ROUND(SUM(${pool_aum}) / NULLIF(SUM(${pool_holding_share}), 0), 4)"
                  min-height="88px"
                  max-height="180px"
                />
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
                      class="h-3.5 w-3.5 rounded border-slate-300 text-indigo-600"
                      :checked="drawer.form.formula_deps.includes(dep.pool_id)"
                      @change="toggleFormulaDep(dep.pool_id)"
                    />
                    <span>{{ dep.pool_name }}</span>
                    <span class="font-mono text-indigo-500">{{ dep.pool_id }}</span>
                  </label>
                </div>
                <div v-else class="text-[11px] text-indigo-400">暂无可选依赖语义字段</div>
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">描述</label>
              <input v-model="drawer.form.pool_desc" placeholder="字段业务含义说明" class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none" />
            </div>
            <div class="flex items-center gap-2">
              <input id="pool-time-axis" v-model="drawer.form.is_time_axis" type="checkbox" class="h-4 w-4 rounded border-slate-300 accent-blue-600" />
              <label for="pool-time-axis" class="text-sm text-slate-700">标记为时间轴语义字段</label>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">同义词（逗号或换行分隔）</label>
              <input v-model="drawer.form.synonyms_text" placeholder="例如：总资产, 资产总计, 规模合计" class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none" />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">枚举字典（JSON 对象，可留空）</label>
              <CodeEditor v-model="drawer.form.enum_values_text" lang="json" placeholder='例如：{"权益类": "01", "固收类": "02"}' min-height="84px" max-height="160px" />
            </div>

            <!-- 主映射 + 同实体副映射 -->
            <div v-if="drawer.mode === 'edit'" class="rounded-xl border border-slate-200 p-3">
              <div class="mb-2 flex items-center justify-between">
                <div class="text-xs font-semibold text-slate-700">物理映射（主映射 + 同实体副映射）</div>
                <span class="text-[11px] text-slate-400">共 {{ drawerMappings.length }} 条</span>
              </div>
              <div v-if="drawerMappings.length" class="mb-3 space-y-1.5">
                <div
                  v-for="mapping in drawerMappings"
                  :key="mapping.mapping_id"
                  class="flex items-center justify-between gap-2 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-[11px]"
                >
                  <div class="flex min-w-0 items-center gap-1.5">
                    <span
                      class="shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-medium"
                      :class="
                        mapping.is_primary
                          ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                          : 'border-slate-200 bg-white text-slate-500'
                      "
                    >
                      {{ mapping.is_primary ? '主映射' : '副映射' }}
                    </span>
                    <code class="truncate font-mono text-slate-700">{{ mappingTargetLabel(mapping) }}</code>
                  </div>
                  <button
                    type="button"
                    class="shrink-0 text-[11px] text-rose-500 hover:text-rose-700"
                    @click="removeMapping(mapping)"
                  >
                    删除
                  </button>
                </div>
              </div>
              <div v-else class="mb-3 text-[11px] text-rose-500">尚未配置物理映射</div>
              <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <select
                  v-model="mappingForm.obj_id"
                  class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
                >
                  <option value="">选择物理对象</option>
                  <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                    {{ obj.obj_name }}（{{ obj.obj_id }}）
                  </option>
                </select>
                <input
                  v-model="mappingForm.field_name"
                  placeholder="物理列名，如 prod_code"
                  class="w-full rounded-lg border border-slate-300 px-2 py-1.5 font-mono text-xs focus:border-blue-500 focus:outline-none"
                />
              </div>
              <div class="mt-2 flex flex-wrap items-center justify-between gap-2">
                <label class="inline-flex items-center gap-1.5 text-xs text-slate-600">
                  <input v-model="mappingForm.is_primary" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 accent-blue-600" />
                  设为主映射（同一语义字段仅允许一条主映射）
                </label>
                <button
                  type="button"
                  :disabled="mappingForm.saving"
                  class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:bg-blue-100 disabled:opacity-50"
                  @click="addMapping"
                >
                  {{ mappingForm.saving ? '添加中…' : '+ 添加映射' }}
                </button>
              </div>
            </div>

            <div v-if="drawer.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {{ drawer.error }}
            </div>
          </div>

          <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
            <button type="button" class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="drawer.open = false">
              关闭
            </button>
            <button
              type="button"
              :disabled="drawer.saving"
              class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
              @click="savePool"
            >
              {{ drawer.saving ? '保存中…' : '保存语义字段' }}
            </button>
          </div>
        </aside>
      </div>
    </Transition>

    <!-- 物理对象一键导入配置台（吸收旧 Studio 实用能力） -->
    <SemanticFieldStudio
      :open="studioOpen"
      :object-id="studioObjectId || null"
      :object-name="studioObjectName"
      @close="studioOpen = false"
      @changed="loadAll"
    />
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
