<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Link2, Plus, RefreshCw, Search, Sparkles } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import CodeEditor from '@/components/CodeEditor.vue'
import SqlExpandConfirmModal from '@/components/SqlExpandConfirmModal.vue'
import { api } from '@/api/client'
import type {
  DataObjectCreate,
  DataObjectOut,
  DataObjectUpdate,
  DatasourceOut,
  DatasourceTestResponse,
  DomainOut,
  DryRunResponse,
  EntityRecord,
  SemanticFieldImportActionItem,
  SemanticFieldImportPreviewResponse,
  SemanticFieldPreviewColumn,
  SemanticColumnMeta,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

type ActionKey = 'BIND_SECONDARY' | 'MARK_JOIN_ONLY' | 'CREATE_NEW'

interface MountedEntityBadge {
  entity_id: string
  entity_name: string
  binding_role: string
  datasource_id: string
  business_key_col: string
}

interface PreviewDraftRow {
  physical_col: string
  comment: string
  inferred_type: string
  action: ActionKey
  reason: string
  pool_id: string | null
  pool_name: string | null
  suggested_pool_id: string | null
  suggested_pool_name: string | null
  entity_id: string | null
  ai_visible: boolean
  is_join_only: boolean
  existing_mapping: boolean
  selected: boolean
}

const objects = ref<DataObjectOut[]>([])
const datasources = ref<DatasourceOut[]>([])
const domains = ref<DomainOut[]>([])
const entities = ref<EntityRecord[]>([])
const objectColumns = ref<Record<string, string[]>>({})
const loading = ref(false)
const keyword = ref('')

const ACTION_OPTIONS: Array<{ value: ActionKey; label: string; cls: string }> = [
  {
    value: 'BIND_SECONDARY',
    label: '关联为副映射',
    cls: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  },
  {
    value: 'MARK_JOIN_ONLY',
    label: '标为仅关联外键',
    cls: 'border-amber-200 bg-amber-50 text-amber-700',
  },
  {
    value: 'CREATE_NEW',
    label: '新建语义字段',
    cls: 'border-blue-200 bg-blue-50 text-blue-700',
  },
]

function actionClass(action?: string | null): string {
  return (
    ACTION_OPTIONS.find((item) => item.value === action)?.cls ||
    'border-slate-200 bg-slate-50 text-slate-600'
  )
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function dialectLabel(dialect?: string | null): string {
  const key = String(dialect || 'postgres').toLowerCase()
  if (key === 'clickhouse') return 'ClickHouse'
  if (key === 'mysql') return 'MySQL'
  return 'PostgreSQL'
}

function dialectBadgeClass(dialect?: string | null): string {
  const key = String(dialect || 'postgres').toLowerCase()
  if (key === 'clickhouse') return 'border-amber-300 bg-amber-100 text-amber-900'
  if (key === 'mysql') return 'border-sky-200 bg-sky-50 text-sky-700'
  return 'border-slate-200 bg-slate-100 text-slate-600'
}

function datasourceName(dsId?: string | null): string {
  if (!dsId) return '默认数据仓库'
  const found = datasources.value.find((item) => item.ds_id === dsId)
  return found ? found.ds_name : dsId
}

function datasourceDialect(dsId?: string | null): string {
  if (!dsId) return 'postgres'
  const found = datasources.value.find((item) => item.ds_id === dsId)
  return found?.dialect || 'postgres'
}

const mountedEntitiesByObject = computed<Record<string, MountedEntityBadge[]>>(() => {
  const map: Record<string, MountedEntityBadge[]> = {}
  for (const entity of entities.value) {
    for (const binding of entity.bindings || []) {
      const objId = String(binding.object_id || '')
      if (!objId) continue
      const bucket = map[objId] || []
      if (!bucket.some((item) => item.entity_id === entity.entity_id)) {
        bucket.push({
          entity_id: entity.entity_id,
          entity_name: entity.entity_name,
          binding_role: binding.binding_role || '',
          datasource_id: binding.datasource_id || '',
          business_key_col: binding.business_key_col || '',
        })
      }
      map[objId] = bucket
    }
  }
  return map
})

const filteredObjects = computed(() => {
  const term = keyword.value.trim().toLowerCase()
  if (!term) return objects.value
  return objects.value.filter((obj) => {
    const haystack = [
      obj.obj_id,
      obj.obj_name,
      obj.table_name,
      obj.obj_desc,
      obj.datasource_id,
      obj.domain_id,
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(term)
  })
})

async function loadObjectColumns(objectList: DataObjectOut[]): Promise<void> {
  const results = await Promise.all(
    objectList.map(async (obj) => {
      try {
        const result = await api.dryRunObject(
          obj.sql_template,
          obj.datasource_id || 'ds_default_pg',
        )
        return [obj.obj_id, result.valid && Array.isArray(result.columns) ? result.columns : []] as const
      } catch {
        return [obj.obj_id, [] as string[]] as const
      }
    }),
  )
  const next: Record<string, string[]> = {}
  for (const [objId, columns] of results) next[objId] = columns
  objectColumns.value = next
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [objectData, datasourceData, domainData, entityData] = await Promise.all([
      api.listObjects(),
      api.listDatasources(),
      api.listDomains(),
      api.listAssetEntities(),
    ])
    objects.value = objectData
    datasources.value = datasourceData
    domains.value = domainData
    entities.value = entityData
    await loadObjectColumns(objectData)
  } catch (error) {
    showToast(`加载数据对象失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function jumpToEntity(entityId: string): void {
  try {
    window.sessionStorage.setItem('chatbi:focus-entity-id', entityId)
  } catch {
    // sessionStorage 不可用时忽略
  }
  window.dispatchEvent(
    new CustomEvent('chatbi:navigate', { detail: { key: 'assets-entities' } }),
  )
}

/* ----------------------------- 数据对象编辑 ----------------------------- */

const objectModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  dryRunLoading: false,
  dryRunResult: null as DryRunResponse | null,
  form: {
    obj_id: '',
    obj_name: '',
    obj_desc: '',
    table_name: '',
    sql_template: '',
    grain: 'PRODUCT',
    layer_weight: 10,
    latest_biz_date: '',
    rls_policy_key: '',
    status: 'ACTIVE',
    domain_id: 'dom_product',
    datasource_id: 'ds_default_pg',
  },
})

const sqlExpandModal = reactive({
  open: false,
  loading: false,
  expanded_sql: '',
  columns: [] as SemanticColumnMeta[],
  pending: null as null | (() => Promise<void>),
})

function openObjectModal(obj?: DataObjectOut): void {
  objectModal.error = ''
  objectModal.dryRunResult = null
  if (obj) {
    objectModal.mode = 'edit'
    objectModal.form.obj_id = obj.obj_id
    objectModal.form.obj_name = obj.obj_name
    objectModal.form.obj_desc = obj.obj_desc
    objectModal.form.table_name = obj.table_name
    objectModal.form.sql_template = obj.sql_template
    objectModal.form.grain = obj.grain
    objectModal.form.layer_weight = obj.layer_weight
    objectModal.form.latest_biz_date = obj.latest_biz_date || ''
    objectModal.form.rls_policy_key = obj.rls_policy_key || ''
    objectModal.form.status = obj.status || 'ACTIVE'
    objectModal.form.domain_id = obj.domain_id || 'dom_product'
    objectModal.form.datasource_id = obj.datasource_id || 'ds_default_pg'
  } else {
    objectModal.mode = 'create'
    objectModal.form.obj_id = ''
    objectModal.form.obj_name = ''
    objectModal.form.obj_desc = ''
    objectModal.form.table_name = ''
    objectModal.form.sql_template = ''
    objectModal.form.grain = 'PRODUCT'
    objectModal.form.layer_weight = 10
    objectModal.form.latest_biz_date = ''
    objectModal.form.rls_policy_key = ''
    objectModal.form.status = 'ACTIVE'
    objectModal.form.domain_id = domains.value[0]?.domain_id || 'dom_product'
    objectModal.form.datasource_id =
      datasources.value.find((item) => item.is_default)?.ds_id ||
      datasources.value[0]?.ds_id ||
      'ds_default_pg'
  }
  objectModal.open = true
}

async function precheckStarBeforeAction(action: () => Promise<void>): Promise<void> {
  if (objectModal.saving || objectModal.dryRunLoading) return
  const sqlTemplate = objectModal.form.sql_template.trim()
  if (!sqlTemplate) {
    await action()
    return
  }
  objectModal.error = ''
  objectModal.dryRunLoading = true
  try {
    const inspection = await api.inspectAndExpandSql({
      datasource_id: objectModal.form.datasource_id || 'ds_default_pg',
      sql_definition: sqlTemplate,
    })
    if (inspection.has_star && inspection.expanded_sql) {
      sqlExpandModal.open = true
      sqlExpandModal.loading = false
      sqlExpandModal.expanded_sql = inspection.expanded_sql
      sqlExpandModal.columns = inspection.columns || []
      sqlExpandModal.pending = action
      return
    }
  } catch (error) {
    objectModal.error = `SQL 预检失败：${errorMessage(error)}`
    return
  } finally {
    objectModal.dryRunLoading = false
  }
  await action()
}

function confirmSqlExpansion(sql: string): void {
  const pending = sqlExpandModal.pending
  objectModal.form.sql_template = sql
  sqlExpandModal.open = false
  sqlExpandModal.pending = null
  showToast('已转化为带 /*字段注释*/ 的显式 SELECT 语句')
  if (pending) void pending()
}

function cancelSqlExpansion(): void {
  sqlExpandModal.open = false
  sqlExpandModal.pending = null
}

async function runObjectDryRunCore(): Promise<void> {
  if (objectModal.dryRunLoading || !objectModal.form.sql_template.trim()) return
  objectModal.dryRunLoading = true
  objectModal.error = ''
  try {
    objectModal.dryRunResult = await api.dryRunObject(
      objectModal.form.sql_template.trim(),
      objectModal.form.datasource_id || undefined,
    )
  } catch (error) {
    objectModal.error = `SQL 语法测试失败：${errorMessage(error)}`
  } finally {
    objectModal.dryRunLoading = false
  }
}

async function runObjectDryRun(): Promise<void> {
  if (objectModal.dryRunLoading || !objectModal.form.sql_template.trim()) return
  await precheckStarBeforeAction(runObjectDryRunCore)
}

watch(
  () => objectModal.form.sql_template,
  () => {
    if (objectModal.dryRunResult) objectModal.dryRunResult = null
  },
)

async function persistObject(): Promise<void> {
  if (objectModal.saving) return
  objectModal.error = ''
  objectModal.saving = true
  try {
    const objId = objectModal.form.obj_id.trim()
    const objName = objectModal.form.obj_name.trim()
    const sqlTemplate = objectModal.form.sql_template.trim()
    if (!objId) throw new Error('对象 ID 不能为空')
    if (!objName) throw new Error('对象名称不能为空')
    if (!sqlTemplate) throw new Error('SQL 模板不能为空')
    const layerWeight = Number(objectModal.form.layer_weight)
    if (!Number.isFinite(layerWeight) || layerWeight < 1) {
      throw new Error('层级权重必须为正整数')
    }
    if (objectModal.mode === 'create') {
      const payload: DataObjectCreate = {
        obj_id: objId,
        obj_name: objName,
        obj_desc: objectModal.form.obj_desc.trim(),
        table_name: objectModal.form.table_name.trim(),
        sql_template: sqlTemplate,
        grain: objectModal.form.grain.trim() || 'UNKNOWN',
        layer_weight: layerWeight,
        latest_biz_date: objectModal.form.latest_biz_date.trim() || null,
        rls_policy_key: objectModal.form.rls_policy_key.trim() || null,
        status: objectModal.form.status,
        domain_id: objectModal.form.domain_id || 'dom_product',
        datasource_id: objectModal.form.datasource_id || 'ds_default_pg',
      }
      await api.createObject(payload)
      showToast('数据对象已创建')
    } else {
      const payload: DataObjectUpdate = {
        obj_name: objName,
        obj_desc: objectModal.form.obj_desc.trim(),
        table_name: objectModal.form.table_name.trim(),
        sql_template: sqlTemplate,
        grain: objectModal.form.grain.trim() || 'UNKNOWN',
        layer_weight: layerWeight,
        latest_biz_date: objectModal.form.latest_biz_date.trim() || null,
        rls_policy_key: objectModal.form.rls_policy_key.trim() || null,
        status: objectModal.form.status,
        domain_id: objectModal.form.domain_id || 'dom_product',
        datasource_id: objectModal.form.datasource_id || 'ds_default_pg',
      }
      await api.updateObject(objId, payload)
      showToast('数据对象已保存')
    }
    objectModal.open = false
    await loadAll()
  } catch (error) {
    objectModal.error = errorMessage(error)
  } finally {
    objectModal.saving = false
  }
}

async function saveObject(): Promise<void> {
  if (objectModal.saving || objectModal.dryRunLoading) return
  await precheckStarBeforeAction(persistObject)
}

async function deleteObject(obj: DataObjectOut): Promise<void> {
  if (!window.confirm(`确认删除数据对象「${obj.obj_name}」？关联语义字段映射与物理关系将级联删除。`)) return
  try {
    await api.deleteObject(obj.obj_id)
    showToast('数据对象已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 数据预览（输出列与注释探测） ----------------------------- */

const dataPreviewModal = reactive({
  open: false,
  loading: false,
  object: null as DataObjectOut | null,
  hasStar: false,
  expandedSql: '',
  columns: [] as SemanticColumnMeta[],
})

async function openDataPreview(obj: DataObjectOut): Promise<void> {
  dataPreviewModal.open = true
  dataPreviewModal.loading = true
  dataPreviewModal.object = obj
  dataPreviewModal.columns = []
  dataPreviewModal.expandedSql = ''
  dataPreviewModal.hasStar = false
  try {
    const inspection = await api.inspectAndExpandSql({
      datasource_id: obj.datasource_id || 'ds_default_pg',
      sql_definition: obj.sql_template,
    })
    dataPreviewModal.hasStar = Boolean(inspection.has_star)
    dataPreviewModal.expandedSql = inspection.expanded_sql || ''
    dataPreviewModal.columns = inspection.columns || []
  } catch (error) {
    showToast(`数据预览失败：${errorMessage(error)}`, 'error')
    dataPreviewModal.open = false
  } finally {
    dataPreviewModal.loading = false
  }
}

/* ----------------------------- 同步物理列到语义字段（防重名预检弹窗） ----------------------------- */

const importPreview = reactive({
  open: false,
  loading: false,
  executing: false,
  object: null as DataObjectOut | null,
  result: null as SemanticFieldImportPreviewResponse | null,
  rows: [] as PreviewDraftRow[],
  summary: {} as Record<string, number>,
})

const selectedImportCount = computed(
  () => importPreview.rows.filter((row) => row.selected).length,
)

const selectedImportCounts = computed(() => {
  const counts: Record<ActionKey, number> = {
    BIND_SECONDARY: 0,
    MARK_JOIN_ONLY: 0,
    CREATE_NEW: 0,
  }
  for (const row of importPreview.rows) {
    if (row.selected) counts[row.action] += 1
  }
  return counts
})

function draftRowFromPreview(col: SemanticFieldPreviewColumn): PreviewDraftRow {
  const action = (col.action || col.recommended_action || 'CREATE_NEW') as ActionKey
  return {
    physical_col: col.physical_col,
    comment: col.comment || '',
    inferred_type: col.inferred_type || 'OTHER',
    action,
    reason: col.reason || '',
    pool_id: col.target_pool_id || (action === 'BIND_SECONDARY' ? col.pool_id || null : null),
    pool_name: col.target_pool_name || (action === 'BIND_SECONDARY' ? col.pool_name || null : null),
    suggested_pool_id: col.suggested_pool_id || null,
    suggested_pool_name: col.suggested_pool_name || col.comment || col.physical_col,
    entity_id: col.entity_id || null,
    ai_visible: action === 'MARK_JOIN_ONLY' ? false : Boolean(col.ai_visible),
    is_join_only: action === 'MARK_JOIN_ONLY' ? true : Boolean(col.is_join_only),
    existing_mapping: Boolean(col.existing_mapping),
    selected: true,
  }
}

async function openImportPreview(obj: DataObjectOut): Promise<void> {
  importPreview.open = true
  importPreview.loading = true
  importPreview.object = obj
  importPreview.result = null
  importPreview.rows = []
  importPreview.summary = {}
  try {
    const result = await api.previewSemanticImport(obj.obj_id)
    importPreview.result = result
    importPreview.summary = result.summary || {}
    importPreview.rows = (result.columns || []).map(draftRowFromPreview)
  } catch (error) {
    showToast(`进入智能预检失败：${errorMessage(error)}`, 'error')
    importPreview.open = false
  } finally {
    importPreview.loading = false
  }
}

function applyRecommendedAction(row: PreviewDraftRow): void {
  if (row.action === 'MARK_JOIN_ONLY') {
    row.ai_visible = false
    row.is_join_only = true
  } else if (row.action === 'BIND_SECONDARY') {
    row.is_join_only = false
  } else {
    row.ai_visible = true
    row.is_join_only = false
  }
}

function toggleAllPreviewRows(selected: boolean): void {
  for (const row of importPreview.rows) row.selected = selected
}

async function executeImportPreview(): Promise<void> {
  const obj = importPreview.object
  if (!obj || importPreview.executing) return
  if (importPreview.executing) return
  const picked = importPreview.rows.filter((row) => row.selected)
  if (!picked.length) {
    showToast('请至少勾选一个物理列', 'error')
    return
  }
  const items: SemanticFieldImportActionItem[] = picked.map((row) => ({
    physical_col: row.physical_col,
    action: row.action,
    comment: row.comment,
    inferred_type: row.inferred_type,
    pool_id:
      row.action === 'BIND_SECONDARY'
        ? row.pool_id
        : row.action === 'CREATE_NEW'
          ? row.suggested_pool_id
          : row.suggested_pool_id,
    target_pool_id: row.action === 'BIND_SECONDARY' ? row.pool_id : null,
    suggested_pool_id: row.suggested_pool_id,
    pool_name: row.pool_name || row.suggested_pool_name || row.comment || row.physical_col,
    entity_id: row.entity_id,
    ai_visible: row.action === 'MARK_JOIN_ONLY' ? false : row.ai_visible,
    is_join_only: row.action === 'MARK_JOIN_ONLY' ? true : row.is_join_only,
  }))
  importPreview.executing = true
  try {
    const result = await api.importSemanticFields(obj.obj_id, { items })
    showToast(
      `已同步 ${result.imported_count} 个物理列：副映射 ${result.bound_secondary_count} 个 · 仅关联外键 ${result.join_only_count} 个 · 新建语义字段 ${result.created_pools} 个`,
    )
    importPreview.open = false
    await loadAll()
  } catch (error) {
    showToast(`同步物理列失败：${errorMessage(error)}`, 'error')
  } finally {
    importPreview.executing = false
  }
}

/* ----------------------------- 物理数据源探针（只读） ----------------------------- */

const probingDs = reactive<Record<string, boolean>>({})
const lastProbe = ref<DatasourceTestResponse | null>(null)

async function probeDatasource(dsId?: string | null): Promise<void> {
  const target = dsId || 'ds_default_pg'
  if (probingDs[target]) return
  probingDs[target] = true
  try {
    const result = await api.testDatasource(target)
    lastProbe.value = result
    if (result.success) {
      showToast(`数据源探针通过：${result.message}`)
    } else {
      showToast(`数据源探针失败：${result.message || result.error || '未知错误'}`, 'error')
    }
  } catch (error) {
    showToast(`数据源探针失败：${errorMessage(error)}`, 'error')
  } finally {
    probingDs[target] = false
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
      title="数据对象管理"
      description="浏览物理表与逻辑 SQL、自动将 SELECT * 展开为带注释的显式字段并抽取物理列，为语义字段导入防重名预检与单轨实体关系映射提供统一物理对象底座。"
    >
      <div class="relative">
        <Search class="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
        <input
          v-model="keyword"
          type="text"
          placeholder="搜索对象 / 表 / 数据源"
          class="h-9 w-52 rounded-lg border border-slate-200 bg-white pl-8 pr-2.5 text-xs text-slate-700 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
        />
      </div>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        对象 <span class="font-semibold text-slate-900">{{ objects.length }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm hover:text-blue-700 disabled:opacity-50"
        :disabled="loading"
        @click="loadAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新对象
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openObjectModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增数据对象
      </button>
    </PageHeader>

    <div
      v-if="filteredObjects.length === 0"
      class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400"
    >
      {{ loading ? '加载中…' : '暂无数据对象' }}
    </div>

    <div v-for="obj in filteredObjects" :key="obj.obj_id" class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
      <div class="flex flex-wrap items-start justify-between gap-3">
        <div class="min-w-0">
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="text-base font-semibold text-slate-900">{{ obj.obj_name }}</h3>
            <span class="rounded-md border border-blue-100 bg-blue-50 px-1.5 py-0.5 font-mono text-[11px] text-blue-600">
              {{ obj.obj_id }}
            </span>
            <span
              class="rounded-full px-2 py-0.5 text-[10px] font-medium"
              :class="obj.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
            >
              {{ obj.status }}
            </span>
          </div>
          <p v-if="obj.obj_desc" class="mt-1 text-xs text-slate-500">{{ obj.obj_desc }}</p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:border-blue-300 hover:bg-blue-100"
            @click="openImportPreview(obj)"
          >
            <Sparkles class="h-3.5 w-3.5" />
            同步物理列到语义字段
          </button>
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:text-blue-700"
            @click="openDataPreview(obj)"
          >
            数据预览
          </button>
          <button class="text-xs font-medium text-blue-600 hover:text-blue-800" @click="openObjectModal(obj)">
            编辑 SQL
          </button>
          <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteObject(obj)">
            删除
          </button>
        </div>
      </div>

      <div class="mt-3 grid grid-cols-2 gap-2 text-xs sm:grid-cols-3 lg:grid-cols-6">
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">物理表</div>
          <div class="mt-0.5 break-all font-mono text-slate-700">{{ obj.table_name || '-' }}</div>
        </div>
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">数据源</div>
          <div class="mt-0.5 flex flex-wrap items-center gap-1.5">
            <span class="break-all font-medium text-slate-700">{{ datasourceName(obj.datasource_id) }}</span>
            <span
              class="inline-flex items-center rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
              :class="dialectBadgeClass(datasourceDialect(obj.datasource_id))"
            >
              {{ dialectLabel(datasourceDialect(obj.datasource_id)) }}
            </span>
          </div>
        </div>
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">粒度</div>
          <div class="mt-0.5 font-medium text-slate-700">{{ obj.grain }}</div>
        </div>
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">所属业务域</div>
          <div class="mt-0.5 font-medium text-slate-700">{{ obj.domain_id || '-' }}</div>
        </div>
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">物理列数</div>
          <div class="mt-0.5 font-medium text-slate-700">{{ objectColumns[obj.obj_id]?.length ?? 0 }}</div>
        </div>
        <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
          <div class="text-[10px] text-slate-500">数据源探针</div>
          <button
            type="button"
            class="mt-0.5 text-xs font-medium text-emerald-600 hover:text-emerald-800 disabled:opacity-50"
            :disabled="probingDs[obj.datasource_id || 'ds_default_pg']"
            @click="probeDatasource(obj.datasource_id)"
          >
            {{ probingDs[obj.datasource_id || 'ds_default_pg'] ? '探测中…' : '只读探针测试' }}
          </button>
        </div>
      </div>

      <div class="mt-3">
        <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">SQL Template</div>
        <pre class="custom-scrollbar overflow-x-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100">{{ obj.sql_template }}</pre>
      </div>

      <div class="mt-3">
        <div class="mb-1.5 flex flex-wrap items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
          <Link2 class="h-3.5 w-3.5" />
          已挂载业务实体（只读引用）
        </div>
        <div v-if="(mountedEntitiesByObject[obj.obj_id] || []).length" class="flex flex-wrap gap-1.5">
          <button
            v-for="entity in mountedEntitiesByObject[obj.obj_id]"
            :key="entity.entity_id"
            type="button"
            class="inline-flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 px-2.5 py-1 text-[11px] font-medium text-blue-700 transition hover:bg-blue-100"
            :title="`实体 ${entity.entity_id} · ${entity.binding_role} · 业务键 ${entity.business_key_col}；点击跳转业务实体管理`"
            @click="jumpToEntity(entity.entity_id)"
          >
            {{ entity.entity_name }}
            <span class="font-mono text-[10px] text-blue-500">{{ entity.entity_id }}</span>
            <span class="rounded bg-white/80 px-1 text-[10px] text-blue-600">{{ entity.binding_role }}</span>
          </button>
        </div>
        <span v-else class="text-[11px] text-slate-400">
          尚未被任何业务实体挂载；如需挂载请前往「数据资产管理 → 业务实体管理」维护。
        </span>
      </div>
    </div>

    <!-- 数据对象编辑弹窗 -->
    <div
      v-if="objectModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="objectModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-5xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ objectModal.mode === 'create' ? '新增数据对象' : '编辑数据对象' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="objectModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">对象 ID *</label>
              <input
                v-model="objectModal.form.obj_id"
                :disabled="objectModal.mode === 'edit'"
                placeholder="例如 obj_prod_master"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">对象名称 *</label>
              <input
                v-model="objectModal.form.obj_name"
                placeholder="例如 产品主数据"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">物理表名</label>
              <input
                v-model="objectModal.form.table_name"
                placeholder="例如 dwd_prod_info"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">粒度</label>
              <input
                v-model="objectModal.form.grain"
                placeholder="PRODUCT / PRODUCT_DATE / CUSTOM"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">层级权重（越小越优先）</label>
              <input
                v-model.number="objectModal.form.layer_weight"
                type="number"
                min="1"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">最新就绪日（可留空）</label>
              <input
                v-model="objectModal.form.latest_biz_date"
                placeholder="例如 2026-12-18"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">RLS 策略 Key（可留空）</label>
              <input
                v-model="objectModal.form.rls_policy_key"
                placeholder="例如 rls_fund_manager"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="objectModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
              <select
                v-model="objectModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
                <option v-if="!domains.some((d) => d.domain_id === objectModal.form.domain_id)" :value="objectModal.form.domain_id">
                  {{ objectModal.form.domain_id || 'dom_product' }}
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属数据源</label>
              <select
                v-model="objectModal.form.datasource_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="ds in datasources" :key="ds.ds_id" :value="ds.ds_id">
                  {{ ds.ds_name }}（{{ ds.dialect }} · {{ ds.ds_id }}）
                </option>
                <option
                  v-if="!datasources.some((ds) => ds.ds_id === objectModal.form.datasource_id)"
                  :value="objectModal.form.datasource_id"
                >
                  {{ objectModal.form.datasource_id || 'ds_default_pg' }}
                </option>
              </select>
              <div class="mt-1 text-[11px] text-slate-500">跨库关联查询将通过 sqlglot 转译为对应方言执行。</div>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">描述</label>
            <input
              v-model="objectModal.form.obj_desc"
              placeholder="对象业务含义说明"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div>
            <div class="mb-1.5 flex items-center justify-between">
              <label class="text-xs font-medium text-slate-600">SQL 模板（CodeMirror 6）*</label>
              <button
                :disabled="objectModal.dryRunLoading || !objectModal.form.sql_template.trim()"
                class="inline-flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                @click="runObjectDryRun"
              >
                {{ objectModal.dryRunLoading ? '校验中…' : '校验 SQL / Dry-Run 提取物理列' }}
              </button>
            </div>
            <CodeEditor
              v-model="objectModal.form.sql_template"
              lang="sql"
              placeholder="SELECT prod_code, prod_name FROM dwd_prod_info"
              min-height="220px"
              max-height="360px"
            />
            <div
              v-if="objectModal.dryRunResult"
              class="mt-2 rounded-xl border px-3 py-2.5 text-xs"
              :class="
                objectModal.dryRunResult.valid
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-800'
                  : 'border-rose-200 bg-rose-50 text-rose-700'
              "
            >
              <template v-if="objectModal.dryRunResult.valid">
                <span class="font-semibold">
                  Dry-Run 通过，提取到 {{ objectModal.dryRunResult.columns?.length || 0 }} 个物理列：
                </span>
                <span class="font-mono">{{ (objectModal.dryRunResult.columns || []).join(', ') || '-' }}</span>
              </template>
              <template v-else>
                <span class="font-semibold">SQL 语法校验失败：</span>{{ objectModal.dryRunResult.error }}
              </template>
            </div>
          </div>
          <div v-if="objectModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ objectModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="objectModal.open = false">取消</button>
          <button :disabled="objectModal.saving || objectModal.dryRunLoading" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveObject">
            {{ objectModal.saving ? '保存中…' : '保存数据对象' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 数据预览（输出列与注释探测）弹窗 -->
    <div
      v-if="dataPreviewModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="dataPreviewModal.open = false"
    >
      <div class="flex max-h-[85vh] w-full max-w-4xl flex-col overflow-hidden rounded-2xl bg-white shadow-2xl">
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div>
            <h3 class="text-base font-semibold text-slate-900">
              数据预览 · {{ dataPreviewModal.object?.obj_name || '' }}
            </h3>
            <p class="mt-1 text-xs text-slate-500">
              只读探测物理对象输出列、字段注释与推断角色；不执行任何写操作。
            </p>
          </div>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="dataPreviewModal.open = false">&times;</button>
        </div>
        <div class="custom-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto p-5">
          <div
            v-if="dataPreviewModal.loading"
            class="rounded-xl border border-slate-200 bg-slate-50 p-8 text-center text-sm text-slate-400"
          >
            正在读取物理列与字段注释…
          </div>
          <template v-else>
            <div
              v-if="dataPreviewModal.hasStar"
              class="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-800"
            >
              对象 SQL 包含 SELECT *，以下为自动展开后的显式字段预览；保存前请先完成 SELECT * 自动注释展开。
            </div>
            <div class="overflow-hidden rounded-xl border border-slate-200">
              <div class="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_100px_150px] gap-2 bg-slate-50 px-3 py-2 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                <span>物理列</span>
                <span>字段注释</span>
                <span>推断类型</span>
                <span>建议角色</span>
              </div>
              <div class="custom-scrollbar max-h-72 divide-y divide-slate-100 overflow-y-auto">
                <div
                  v-for="col in dataPreviewModal.columns"
                  :key="col.physical_col"
                  class="grid grid-cols-[minmax(0,1.1fr)_minmax(0,1fr)_100px_150px] items-center gap-2 px-3 py-2 text-xs"
                >
                  <code class="truncate font-mono text-slate-700">{{ col.physical_col }}</code>
                  <span class="truncate text-slate-500">{{ col.comment || '-' }}</span>
                  <span class="truncate font-mono text-[11px] text-slate-600">{{ col.inferred_type }}</span>
                  <span
                    class="inline-flex w-fit rounded-full px-2 py-0.5 text-[10px] font-medium"
                    :class="col.suggested_role === 'METRIC' ? 'bg-amber-50 text-amber-700' : 'bg-sky-50 text-sky-700'"
                  >
                    {{ col.suggested_role === 'METRIC' ? '度量指标' : '维度字段' }}
                  </span>
                </div>
                <div v-if="!dataPreviewModal.columns.length" class="px-3 py-8 text-center text-xs text-slate-400">
                  未探测到输出列
                </div>
              </div>
            </div>
            <div v-if="dataPreviewModal.expandedSql">
              <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">SQL 预览</div>
              <pre class="custom-scrollbar max-h-48 overflow-auto rounded-xl bg-slate-900 p-3 text-[11px] leading-relaxed text-slate-100">{{ dataPreviewModal.expandedSql }}</pre>
            </div>
          </template>
        </div>
        <div class="flex justify-end border-t border-slate-100 px-5 py-3">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="dataPreviewModal.open = false">关闭</button>
        </div>
      </div>
    </div>

    <!-- 同步物理列到语义字段：防重名建议弹窗 -->
    <div
      v-if="importPreview.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="importPreview.open = false"
    >
      <div class="flex max-h-[90vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl bg-white shadow-2xl">
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div class="flex items-start gap-3">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-blue-50 text-blue-600">
              <Sparkles class="h-4 w-4" />
            </div>
            <div>
              <h3 class="text-base font-semibold text-slate-900">
                同步物理列到语义字段 · {{ importPreview.object?.obj_name || '' }}
              </h3>
              <p class="mt-1 text-xs leading-relaxed text-slate-500">
                已按挂载的业务实体与全局业务键给出防重名建议：避免为快照表重复创建同名字段，并将跨实体外键/技术列隔离为仅关联外键，不进入 AI 召回。
              </p>
            </div>
          </div>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="importPreview.open = false">&times;</button>
        </div>

        <div class="custom-scrollbar min-h-0 flex-1 space-y-3 overflow-y-auto p-5">
          <div
            v-if="importPreview.loading"
            class="rounded-xl border border-slate-200 bg-slate-50 p-10 text-center text-sm text-slate-400"
          >
            正在扫描物理列并生成智能建议…
          </div>
          <template v-else>
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-100 bg-slate-50/70 px-3 py-2 text-xs">
              <div class="flex flex-wrap items-center gap-2">
                <span class="font-medium text-slate-700">推荐统计：</span>
                <span class="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-emerald-700">
                  关联为副映射 {{ importPreview.summary.BIND_SECONDARY || 0 }}
                </span>
                <span class="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700">
                  标为仅关联外键 {{ importPreview.summary.MARK_JOIN_ONLY || 0 }}
                </span>
                <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-blue-700">
                  新建语义字段 {{ importPreview.summary.CREATE_NEW || 0 }}
                </span>
              </div>
              <div class="flex items-center gap-2 text-[11px]">
                <button type="button" class="text-blue-600 hover:underline" @click="toggleAllPreviewRows(true)">全选</button>
                <button type="button" class="text-slate-500 hover:underline" @click="toggleAllPreviewRows(false)">取消</button>
              </div>
            </div>

            <div class="overflow-hidden rounded-xl border border-slate-200">
              <div class="grid grid-cols-[28px_minmax(0,1.1fr)_minmax(0,1fr)_170px_minmax(0,1.2fr)] gap-2 bg-slate-50 px-3 py-2 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
                <span></span>
                <span>物理列</span>
                <span>字段注释 / 类型</span>
                <span>确认动作</span>
                <span>目标语义字段 / 原因</span>
              </div>
              <div class="custom-scrollbar max-h-[46vh] divide-y divide-slate-100 overflow-y-auto">
                <div
                  v-for="row in importPreview.rows"
                  :key="row.physical_col"
                  class="grid grid-cols-[28px_minmax(0,1.1fr)_minmax(0,1fr)_170px_minmax(0,1.2fr)] items-start gap-2 px-3 py-2.5 text-xs"
                  :class="row.selected ? '' : 'opacity-50'"
                >
                  <input
                    v-model="row.selected"
                    type="checkbox"
                    class="mt-0.5 h-3.5 w-3.5 rounded border-slate-300 text-blue-600"
                  />
                  <div class="min-w-0">
                    <code class="break-all font-mono font-semibold text-slate-700">{{ row.physical_col }}</code>
                    <div v-if="row.existing_mapping" class="mt-0.5 text-[10px] text-slate-400">已有映射</div>
                  </div>
                  <div class="min-w-0">
                    <div class="truncate text-slate-600">{{ row.comment || '-' }}</div>
                    <div class="mt-0.5 font-mono text-[10px] text-slate-400">{{ row.inferred_type }}</div>
                  </div>
                  <select
                    v-model="row.action"
                    class="w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-[11px] font-medium focus:border-blue-500 focus:outline-none"
                    :class="actionClass(row.action)"
                    @change="applyRecommendedAction(row)"
                  >
                    <option v-for="opt in ACTION_OPTIONS" :key="opt.value" :value="opt.value">
                      {{ opt.label }}
                    </option>
                  </select>
                  <div class="min-w-0 space-y-1">
                    <div v-if="row.action === 'BIND_SECONDARY'" class="text-[11px] text-emerald-700">
                      复用已有字段：<span class="font-mono">{{ row.pool_id || '-' }}</span>
                      <span v-if="row.pool_name" class="text-slate-500">（{{ row.pool_name }}）</span>
                    </div>
                    <div v-else-if="row.action === 'MARK_JOIN_ONLY'" class="text-[11px] text-amber-700">
                      标记为仅关联外键：不进 AI 召回（ai_visible=false / is_join_only=true）
                    </div>
                    <div v-else class="text-[11px] text-blue-700">
                      新建独立语义字段：<span class="font-mono">{{ row.suggested_pool_id || '-' }}</span>
                    </div>
                    <div class="text-[10px] leading-relaxed text-slate-400">{{ row.reason }}</div>
                  </div>
                </div>
                <div v-if="!importPreview.rows.length" class="px-3 py-10 text-center text-sm text-slate-400">
                  未扫描到可导入的物理列
                </div>
              </div>
            </div>
          </template>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-3">
          <div class="text-[11px] text-slate-500">
            已勾选 {{ selectedImportCount }} / {{ importPreview.rows.length }} 列 ·
            副映射 {{ selectedImportCounts.BIND_SECONDARY }} · 仅关联外键 {{ selectedImportCounts.MARK_JOIN_ONLY }} ·
            新建 {{ selectedImportCounts.CREATE_NEW }}
          </div>
          <div class="flex items-center gap-2">
            <button
              type="button"
              class="rounded-lg border border-slate-200 bg-white px-3.5 py-2 text-xs font-medium text-slate-600 hover:border-slate-300"
              @click="importPreview.open = false"
            >
              取消
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
              :disabled="importPreview.loading || importPreview.executing || !selectedImportCount"
              @click="executeImportPreview"
            >
              {{ importPreview.executing ? '同步中…' : '确认并落地导入' }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- SELECT * 自动展开确认弹窗 -->
    <SqlExpandConfirmModal
      :open="sqlExpandModal.open"
      :expanded-sql="sqlExpandModal.expanded_sql"
      :columns="sqlExpandModal.columns"
      :loading="sqlExpandModal.loading"
      @cancel="cancelSqlExpansion"
      @confirm="confirmSqlExpansion"
    />
  </section>
</template>
