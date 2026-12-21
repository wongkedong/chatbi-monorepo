<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import PageHeader from '@/components/PageHeader.vue'
import ObjectRelationCanvas from '@/components/ObjectRelationCanvas.vue'
import RelationEdgeDrawer from '@/components/RelationEdgeDrawer.vue'
import CodeEditor from '@/components/CodeEditor.vue'
import DomainWizardModal from '@/components/DomainWizardModal.vue'
import ImpactConfirmModal from '@/components/ImpactConfirmModal.vue'
import SemanticFieldStudio from '@/components/SemanticFieldStudio.vue'
import SqlExpandConfirmModal from '@/components/SqlExpandConfirmModal.vue'
import { AGG_RULE_OPTIONS, buildPoolRows, rowsToBatchItems } from '@/utils/poolBatch'
import type { BatchPoolRow } from '@/utils/poolBatch'
import { api } from '@/api/client'
import type {
  DataObjectCreate,
  DataObjectOut,
  DataObjectUpdate,
  DatasourceCreate,
  DatasourceOut,
  DatasourceUpdate,
  DomainCreate,
  DomainOut,
  DomainUpdate,
  DryRunResponse,
  EdgeCreate,
  EdgeOut,
  EdgeUpdate,
  ImpactAssessmentResponse,
  EntityConfigCreate,
  EntityConfigOut,
  EntityConfigUpdate,
  FewShotCreate,
  FewShotOut,
  FewShotUpdate,
  FieldPoolCreate,
  FieldPoolOut,
  FieldPoolUpdate,
  JoinKey,
  MappingCreate,
  MappingOut,
  RlsRuleOut,
  SemanticColumnMeta,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean; initialSubTab?: string }>()

const VALID_SUBTABS = [
  'pools',
  'objects',
  'topology',
  'domains',
  'few_shots',
  'entities',
  'datasources',
] as const
type MetaSubTab = (typeof VALID_SUBTABS)[number]

const subTab = ref<MetaSubTab>(
  (VALID_SUBTABS as readonly string[]).includes(props.initialSubTab || '')
    ? (props.initialSubTab as MetaSubTab)
    : 'pools',
)
const pools = ref<FieldPoolOut[]>([])
const objects = ref<DataObjectOut[]>([])
const mappings = ref<MappingOut[]>([])
const edges = ref<EdgeOut[]>([])
const domains = ref<DomainOut[]>([])
const fewShots = ref<FewShotOut[]>([])
const entityConfigs = ref<EntityConfigOut[]>([])
const datasources = ref<DatasourceOut[]>([])
const rlsRules = ref<RlsRuleOut[]>([])
const domainFilter = ref('')
const syncingAi = ref(false)
const loading = ref(false)
const relationViewMode = ref<'canvas' | 'list'>('canvas')
const objectColumns = ref<Record<string, string[]>>({})
const wizardOpen = ref(false)

const filteredPools = computed(() =>
  domainFilter.value
    ? pools.value.filter((pool) => (pool.domain_id || 'dom_product') === domainFilter.value)
    : pools.value,
)
const filteredObjects = computed(() =>
  domainFilter.value
    ? objects.value.filter((obj) => (obj.domain_id || 'dom_product') === domainFilter.value)
    : objects.value,
)
const filteredFewShots = computed(() =>
  domainFilter.value
    ? fewShots.value.filter((shot) => shot.domain_id === domainFilter.value)
    : fewShots.value,
)
const filteredEntityConfigs = computed(() =>
  domainFilter.value
    ? entityConfigs.value.filter(
        (config) => (config.domain_id || 'dom_product') === domainFilter.value,
      )
    : entityConfigs.value,
)

function additivityLabel(value?: string | null): string {
  if (value === 'SEMI_ADDITIVE_LAST') return '时点半可加'
  if (value === 'SEMI_ADDITIVE_AVG') return '时点均值'
  if (value === 'NON_ADDITIVE') return '不可加'
  return '完全可加'
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [
      poolData,
      objectData,
      mappingData,
      edgeData,
      domainData,
      fewShotData,
      entityData,
      datasourceData,
      rlsRuleData,
    ] = await Promise.all([
      api.listPools(),
      api.listObjects(),
      api.listMappings(),
      api.listEdges(),
      api.listDomains(),
      api.listFewShots(),
      api.listEntities(),
      api.listDatasources(),
      api.listRlsRules(),
    ])
    pools.value = poolData
    objects.value = objectData
    mappings.value = mappingData
    edges.value = edgeData
    domains.value = domainData
    fewShots.value = fewShotData
    entityConfigs.value = entityData
    datasources.value = datasourceData
    rlsRules.value = rlsRuleData
    await loadObjectColumns(objectData)
  } catch (error) {
    showToast(`加载元数据失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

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

/* ----------------------------- Task 4：保存/删除前爆炸半径预警 ----------------------------- */

interface ImpactGuardOptions {
  title: string
  actionLabel: string
  targetName: string
  nodeType: string
  nodeId: string
  confirmBefore?: string
}

const impactConfirm = reactive({
  open: false,
  loading: false,
  title: '保存前影响预警',
  actionLabel: '确认继续',
  targetName: '',
  result: null as ImpactAssessmentResponse | null,
  pending: null as null | (() => Promise<void>),
})

async function executeGuardedImpact(
  options: ImpactGuardOptions,
  action: () => Promise<void>,
): Promise<void> {
  if (impactConfirm.loading) return
  impactConfirm.loading = true
  let result: ImpactAssessmentResponse | null = null
  try {
    result = await api.assessLineageImpact({
      node_type: options.nodeType,
      node_id: options.nodeId,
    })
  } catch {
    result = null
  } finally {
    impactConfirm.loading = false
  }
  const risk = String(result?.risk_level || 'LOW').toUpperCase()
  if (result && (risk === 'MEDIUM' || risk === 'HIGH')) {
    impactConfirm.title = options.title
    impactConfirm.actionLabel = options.actionLabel
    impactConfirm.targetName = options.targetName
    impactConfirm.result = result
    impactConfirm.pending = action
    impactConfirm.open = true
    return
  }
  if (options.confirmBefore && !window.confirm(options.confirmBefore)) return
  await action()
}

async function confirmImpactAction(): Promise<void> {
  const pending = impactConfirm.pending
  impactConfirm.open = false
  impactConfirm.pending = null
  if (pending) await pending()
}

function cancelImpactAction(): void {
  impactConfirm.open = false
  impactConfirm.pending = null
}

async function syncAiIndex(): Promise<void> {
  if (syncingAi.value) return
  syncingAi.value = true
  try {
    const result = await api.syncAiIndex()
    if (result.success) {
      showToast(result.message || 'AI 索引全量同步完成')
      await loadAll()
    } else {
      showToast(result.message || 'AI 索引同步失败', 'error')
    }
  } catch (error) {
    showToast(`AI 索引同步失败：${errorMessage(error)}`, 'error')
  } finally {
    syncingAi.value = false
  }
}

watch(
  () => props.initialSubTab,
  (next) => {
    if (next && (VALID_SUBTABS as readonly string[]).includes(next)) {
      subTab.value = next as MetaSubTab
    }
    if (props.active) void loadAll()
  },
)

onMounted(() => {
  if (props.active) void loadAll()
})

watch(
  () => props.active,
  (active) => {
    if (active) void loadAll()
  },
)

/* ----------------------------- 字段池 ----------------------------- */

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
    poolModal.form.pool_desc = pool.pool_desc
    poolModal.form.data_type = pool.data_type || 'STRING'
    poolModal.form.unit = pool.unit || ''
    poolModal.form.lock_level = pool.lock_level || 'SOFT'
    poolModal.form.is_time_axis = pool.is_time_axis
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
  }
  poolModal.open = true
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

async function savePool(): Promise<void> {
  if (poolModal.saving) return
  if (poolModal.mode === 'edit') {
    await executeGuardedImpact(
      {
        title: '保存字段池变更',
        actionLabel: '确认保存字段池',
        targetName: poolModal.form.pool_name || poolModal.form.pool_id,
        nodeType: poolModal.form.pool_kind === 'FORMULA' ? 'FORMULA_POOL' : 'FIELD_POOL',
        nodeId: poolModal.form.pool_id,
      },
      persistPool,
    )
    return
  }
  await persistPool()
}

async function persistPool(): Promise<void> {
  if (poolModal.saving) return
  poolModal.error = ''
  poolModal.saving = true
  try {
    const poolId = poolModal.form.pool_id.trim()
    const poolName = poolModal.form.pool_name.trim()
    if (!poolId) throw new Error('字段池 ID 不能为空')
    if (!poolName) throw new Error('字段池名称不能为空')
    const enumValues = parseEnumValues(poolModal.form.enum_values_text)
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
        formula_expr:
          poolModal.form.pool_kind === 'FORMULA'
            ? poolModal.form.formula_expr.trim()
            : null,
        formula_deps:
          poolModal.form.pool_kind === 'FORMULA'
            ? [...poolModal.form.formula_deps]
            : [],
        additivity: poolModal.form.additivity,
        entity_index_key: poolModal.form.entity_index_key || null,
        masking_rule: 'NONE',
        unmask_roles: [],
        scope_type: 'SHARED_POOL',
        column_comment: '',
      }
      await api.createPool(payload)
      showToast('语义字段已创建，已同步至 cokeai 召回索引')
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
        formula_expr:
          poolModal.form.pool_kind === 'FORMULA'
            ? poolModal.form.formula_expr.trim()
            : null,
        formula_deps:
          poolModal.form.pool_kind === 'FORMULA'
            ? [...poolModal.form.formula_deps]
            : [],
        additivity: poolModal.form.additivity,
        entity_index_key: poolModal.form.entity_index_key || null,
      }
      await api.updatePool(poolId, payload)
      showToast('语义字段已更新，已同步至 cokeai 召回索引')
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
  await executeGuardedImpact(
    {
      title: '删除语义字段',
      actionLabel: '确认删除语义字段',
      targetName: pool.pool_name,
      nodeType: pool.pool_kind === 'FORMULA' ? 'FORMULA_POOL' : 'FIELD_POOL',
      nodeId: pool.pool_id,
      confirmBefore: `确认删除语义字段「${pool.pool_name}」？关联映射将级联删除。`,
    },
    async () => {
      try {
        await api.deletePool(pool.pool_id)
        showToast('语义字段已删除')
        await loadAll()
      } catch (error) {
        showToast(`删除失败：${errorMessage(error)}`, 'error')
      }
    },
  )
}

/* ----------------------------- 数据对象 ----------------------------- */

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

const semanticStudio = reactive({
  open: false,
  object_id: '',
  object_name: '',
})

const lastSavedObjectId = ref('')
const lastSavedObjectName = ref('')
const importingObjectId = ref('')

async function precheckStarBeforeAction(
  action: () => Promise<void>,
): Promise<void> {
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
  objectBatchError.value = ''
  objectBatchResult.value = ''
  try {
    objectModal.dryRunResult = await api.dryRunObject(
      objectModal.form.sql_template.trim(),
      objectModal.form.datasource_id || undefined,
    )
    if (objectModal.dryRunResult.valid) {
      const columns = Array.isArray(objectModal.dryRunResult.columns)
        ? objectModal.dryRunResult.columns
        : []
      objectBatchRows.value = buildPoolRows(columns, pools.value)
    } else {
      objectBatchRows.value = []
    }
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

async function importAndOpenSemanticStudio(
  objId: string,
  objName = '',
): Promise<void> {
  if (!objId || importingObjectId.value) return
  importingObjectId.value = objId
  try {
    const result = await api.importSemanticFields(objId)
    showToast(
      `已同步 ${result.imported_count} 个语义字段（新建 ${result.created_pools} 个）`,
    )
    await loadAll()
    semanticStudio.object_id = objId
    semanticStudio.object_name =
      objName || objects.value.find((item) => item.obj_id === objId)?.obj_name || objId
    semanticStudio.open = true
  } catch (error) {
    showToast(`导入语义字段失败：${errorMessage(error)}`, 'error')
  } finally {
    importingObjectId.value = ''
  }
}

const objectBatchRows = ref<BatchPoolRow[]>([])
const objectBatchLoading = ref(false)
const objectBatchError = ref('')
const objectBatchResult = ref<string>('')

const selectedObjectBatchCount = computed(
  () => objectBatchRows.value.filter((row) => row.selected).length,
)

function toggleAllObjectBatchRows(selected: boolean): void {
  for (const row of objectBatchRows.value) row.selected = selected
}

watch(
  () => objectModal.form.sql_template,
  () => {
    if (objectModal.dryRunResult) {
      objectModal.dryRunResult = null
      objectBatchRows.value = []
      objectBatchError.value = ''
      objectBatchResult.value = ''
    }
  },
)

function openObjectModal(obj?: DataObjectOut): void {
  objectModal.error = ''
  objectModal.dryRunResult = null
  objectBatchRows.value = []
  objectBatchError.value = ''
  objectBatchResult.value = ''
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

function buildObjectCreatePayload(): DataObjectCreate {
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
  return {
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
}

async function batchCreateObjectPools(): Promise<void> {
  if (objectBatchLoading.value) return
  objectBatchError.value = ''
  objectBatchResult.value = ''
  const items = rowsToBatchItems(objectBatchRows.value)
  if (!items.length) {
    objectBatchError.value = '请至少勾选一个物理列'
    return
  }
  const objId = objectModal.form.obj_id.trim()
  if (!objId) {
    objectBatchError.value = '请先填写对象 ID'
    return
  }
  objectBatchLoading.value = true
  try {
    if (objectModal.mode === 'create') {
      await api.createObject(buildObjectCreatePayload())
      objectModal.mode = 'edit'
      showToast('数据对象已保存，正在批量创建字段池与映射')
    }
    const result = await api.batchCreatePools({
      object_id: objId,
      domain_id: objectModal.form.domain_id || 'dom_product',
      items,
    })
    objectBatchResult.value =
      `新建字段池 ${result.created_pools} 个 · 新建映射 ${result.created_mappings} 条` +
      (result.skipped?.length ? ` · 跳过 ${result.skipped.length} 项` : '')
    showToast(
      `批量建池完成：新建 ${result.created_pools} 个字段池、${result.created_mappings} 条映射` +
        (result.skipped?.length ? `，跳过 ${result.skipped.length} 项` : ''),
    )
    await loadAll()
  } catch (error) {
    objectBatchError.value = errorMessage(error)
  } finally {
    objectBatchLoading.value = false
  }
}

async function saveObject(): Promise<void> {
  if (objectModal.saving || objectModal.dryRunLoading) return
  await precheckStarBeforeAction(async () => {
    if (objectModal.mode === 'edit') {
      await executeGuardedImpact(
        {
          title: '保存数据对象变更',
          actionLabel: '确认保存数据对象',
          targetName: objectModal.form.obj_name || objectModal.form.obj_id,
          nodeType: 'DATA_OBJECT',
          nodeId: objectModal.form.obj_id,
        },
        persistObject,
      )
      return
    }
    await persistObject()
  })
}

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
    const latestBizDate = objectModal.form.latest_biz_date.trim() || null
    const rlsPolicyKey = objectModal.form.rls_policy_key.trim() || null
    const layerWeight = Number(objectModal.form.layer_weight)
    if (!Number.isFinite(layerWeight) || layerWeight < 1) {
      throw new Error('层级权重必须为正整数')
    }
    if (objectModal.mode === 'create') {
      await api.createObject(buildObjectCreatePayload())
      showToast('数据对象已创建')
    } else {
      const payload: DataObjectUpdate = {
        obj_name: objName,
        obj_desc: objectModal.form.obj_desc.trim(),
        table_name: objectModal.form.table_name.trim(),
        sql_template: sqlTemplate,
        grain: objectModal.form.grain.trim() || 'UNKNOWN',
        layer_weight: layerWeight,
        latest_biz_date: latestBizDate,
        rls_policy_key: rlsPolicyKey,
        status: objectModal.form.status,
        domain_id: objectModal.form.domain_id || 'dom_product',
        datasource_id: objectModal.form.datasource_id || 'ds_default_pg',
      }
      await api.updateObject(objId, payload)
      showToast('数据对象已保存')
    }
    lastSavedObjectId.value = objId
    lastSavedObjectName.value = objName
    objectModal.open = false
    await loadAll()
  } catch (error) {
    objectModal.error = errorMessage(error)
  } finally {
    objectModal.saving = false
  }
}

async function deleteObject(obj: DataObjectOut): Promise<void> {
  await executeGuardedImpact(
    {
      title: '删除数据对象',
      actionLabel: '确认删除数据对象',
      targetName: obj.obj_name,
      nodeType: 'DATA_OBJECT',
      nodeId: obj.obj_id,
      confirmBefore: `确认删除数据对象「${obj.obj_name}」？关联映射与拓扑边将级联删除。`,
    },
    async () => {
      try {
        await api.deleteObject(obj.obj_id)
        showToast('数据对象已删除')
        await loadAll()
      } catch (error) {
        showToast(`删除失败：${errorMessage(error)}`, 'error')
      }
    },
  )
}

/* ----------------------------- 映射与拓扑 ----------------------------- */

interface MappingGroup {
  pool_id: string
  pool_name: string
  primary: MappingOut[]
  secondary: MappingOut[]
}

const mappingGroups = computed<MappingGroup[]>(() => {
  const groups = new Map<string, MappingGroup>()
  for (const mapping of mappings.value) {
    let group = groups.get(mapping.pool_id)
    if (!group) {
      group = {
        pool_id: mapping.pool_id,
        pool_name: mapping.pool_name || mapping.pool_id,
        primary: [],
        secondary: [],
      }
      groups.set(mapping.pool_id, group)
    }
    if (mapping.is_primary) group.primary.push(mapping)
    else group.secondary.push(mapping)
  }
  return Array.from(groups.values())
})

function formatMapping(mapping: MappingOut): string {
  return `${mapping.obj_name || mapping.obj_id}.${mapping.field_name}`
}

function formatJoinKeys(keys?: Array<Record<string, string>> | null): string {
  if (!keys || keys.length === 0) return '-'
  return keys.map((key) => `${key.left_field ?? ''} = ${key.right_field ?? ''}`).join(' AND ')
}

function objectLabel(objId: string): string {
  return objects.value.find((obj) => obj.obj_id === objId)?.obj_name || objId
}

function formatEnumDict(enumValues: unknown): string {
  if (!enumValues || typeof enumValues !== 'object') return '-'
  return Object.entries(enumValues as Record<string, unknown>)
    .map(([key, value]) => `${key}→${String(value)}`)
    .join(', ')
}

const mappingModal = reactive({
  open: false,
  saving: false,
  error: '',
  form: {
    pool_id: '',
    obj_id: '',
    field_name: '',
    is_primary: false,
  },
})

function openMappingModal(): void {
  mappingModal.error = ''
  mappingModal.form.pool_id = pools.value[0]?.pool_id || ''
  mappingModal.form.obj_id = objects.value[0]?.obj_id || ''
  mappingModal.form.field_name = ''
  mappingModal.form.is_primary = false
  mappingModal.open = true
}

async function saveMapping(): Promise<void> {
  if (mappingModal.saving) return
  mappingModal.error = ''
  mappingModal.saving = true
  try {
    if (!mappingModal.form.pool_id) throw new Error('请选择字段池')
    if (!mappingModal.form.obj_id) throw new Error('请选择数据对象')
    if (!mappingModal.form.field_name.trim()) throw new Error('物理字段名不能为空')
    const payload: MappingCreate = {
      pool_id: mappingModal.form.pool_id,
      obj_id: mappingModal.form.obj_id,
      field_name: mappingModal.form.field_name.trim(),
      is_primary: mappingModal.form.is_primary,
    }
    await api.createMapping(payload)
    showToast('字段池映射已创建')
    mappingModal.open = false
    await loadAll()
  } catch (error) {
    mappingModal.error = errorMessage(error)
  } finally {
    mappingModal.saving = false
  }
}

async function deleteMapping(mapping: MappingOut): Promise<void> {
  if (!window.confirm(`确认删除映射「${mapping.pool_name || mapping.pool_id} → ${mapping.obj_id}.${mapping.field_name}」？`)) {
    return
  }
  try {
    await api.deleteMapping(mapping.mapping_id)
    showToast('映射已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

const edgeModal = reactive({
  open: false,
  saving: false,
  error: '',
  form: {
    left_obj_id: '',
    right_obj_id: '',
    cardinality: '1:1',
    description: '',
    join_keys: [] as JoinKey[],
  },
})

function openEdgeModal(): void {
  edgeModal.error = ''
  edgeModal.form.left_obj_id = objects.value[0]?.obj_id || ''
  edgeModal.form.right_obj_id = objects.value[1]?.obj_id || ''
  edgeModal.form.cardinality = '1:1'
  edgeModal.form.description = ''
  edgeModal.form.join_keys = [{ left_field: '', right_field: '' }]
  edgeModal.open = true
}

function addJoinKey(): void {
  edgeModal.form.join_keys.push({ left_field: '', right_field: '' })
}

function removeJoinKey(index: number): void {
  if (edgeModal.form.join_keys.length <= 1) return
  edgeModal.form.join_keys.splice(index, 1)
}

async function saveEdge(): Promise<void> {
  if (edgeModal.saving) return
  edgeModal.error = ''
  edgeModal.saving = true
  try {
    const leftId = edgeModal.form.left_obj_id
    const rightId = edgeModal.form.right_obj_id
    if (!leftId || !rightId) throw new Error('请选择左右数据对象')
    if (leftId === rightId) throw new Error('左右数据对象不能相同')
    const joinKeys: JoinKey[] = []
    for (const key of edgeModal.form.join_keys) {
      const leftField = key.left_field.trim()
      const rightField = key.right_field.trim()
      if (!leftField || !rightField) {
        if (!leftField && !rightField) continue
        throw new Error('关联键的左右字段必须同时填写')
      }
      joinKeys.push({ left_field: leftField, right_field: rightField })
    }
    if (joinKeys.length === 0) throw new Error('至少填写一组关联键')
    const payload: EdgeCreate = {
      left_obj_id: leftId,
      right_obj_id: rightId,
      cardinality: edgeModal.form.cardinality,
      description: edgeModal.form.description.trim(),
      relation_label: '',
      time_align_mode: 'NONE',
      route_priority: 'NORMAL',
      join_type: 'LEFT',
      join_keys: joinKeys,
    }
    await api.createEdge(payload)
    showToast('关联拓扑边已创建')
    edgeModal.open = false
    await loadAll()
  } catch (error) {
    edgeModal.error = errorMessage(error)
  } finally {
    edgeModal.saving = false
  }
}

async function deleteEdge(edge: EdgeOut): Promise<void> {
  await executeGuardedImpact(
    {
      title: '删除关联关系',
      actionLabel: '确认删除关联关系',
      targetName: `${objectLabel(edge.left_obj_id)} → ${objectLabel(edge.right_obj_id)}`,
      nodeType: 'DATA_OBJECT',
      nodeId: edge.left_obj_id,
      confirmBefore: `确认删除关联边「${objectLabel(edge.left_obj_id)} ↔ ${objectLabel(edge.right_obj_id)}」？`,
    },
    async () => {
      try {
        await api.deleteEdge(edge.edge_id)
        showToast('关联边已删除')
        await loadAll()
      } catch (error) {
        showToast(`删除失败：${errorMessage(error)}`, 'error')
      }
    },
  )
}

/* ----------------------------- Task 2：可视化关系编排抽屉 ----------------------------- */

const edgeDrawer = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  edge: null as EdgeOut | null,
  left_obj_id: '',
  right_obj_id: '',
})

const drawerLeftObject = computed(
  () => objects.value.find((obj) => obj.obj_id === edgeDrawer.left_obj_id) || null,
)
const drawerRightObject = computed(
  () => objects.value.find((obj) => obj.obj_id === edgeDrawer.right_obj_id) || null,
)
const drawerLeftColumns = computed(() => objectColumns.value[edgeDrawer.left_obj_id] || [])
const drawerRightColumns = computed(() => objectColumns.value[edgeDrawer.right_obj_id] || [])

function openCreateEdgeDrawer(payload: { left_obj_id: string; right_obj_id: string }): void {
  edgeDrawer.mode = 'create'
  edgeDrawer.edge = null
  edgeDrawer.error = ''
  edgeDrawer.left_obj_id = payload.left_obj_id
  edgeDrawer.right_obj_id = payload.right_obj_id
  edgeDrawer.open = true
}

function openEditEdgeDrawer(edge: EdgeOut): void {
  edgeDrawer.mode = 'edit'
  edgeDrawer.edge = edge
  edgeDrawer.error = ''
  edgeDrawer.left_obj_id = edge.left_obj_id
  edgeDrawer.right_obj_id = edge.right_obj_id
  edgeDrawer.open = true
}

function closeEdgeDrawer(): void {
  if (edgeDrawer.saving) return
  edgeDrawer.open = false
}

async function saveEdgeDrawer(payload: EdgeCreate | EdgeUpdate): Promise<void> {
  if (edgeDrawer.saving) return
  const performSave = async (): Promise<void> => {
    if (edgeDrawer.saving) return
    edgeDrawer.saving = true
    edgeDrawer.error = ''
    try {
      if (edgeDrawer.mode === 'create') {
        await api.createEdge(payload as EdgeCreate)
        showToast('关联关系已创建')
      } else if (edgeDrawer.edge) {
        await api.updateEdge(edgeDrawer.edge.edge_id, payload as EdgeUpdate)
        showToast('关联关系已更新')
      }
      edgeDrawer.open = false
      await loadAll()
    } catch (error) {
      edgeDrawer.error = errorMessage(error)
    } finally {
      edgeDrawer.saving = false
    }
  }
  if (edgeDrawer.mode === 'edit' && edgeDrawer.edge) {
    await executeGuardedImpact(
      {
        title: '保存关联关系变更',
        actionLabel: '确认保存关联关系',
        targetName: `${objectLabel(edgeDrawer.edge.left_obj_id)} → ${objectLabel(edgeDrawer.edge.right_obj_id)}`,
        nodeType: 'DATA_OBJECT',
        nodeId: edgeDrawer.edge.left_obj_id,
      },
      performSave,
    )
    return
  }
  await performSave()
}

async function deleteEdgeFromDrawer(edge: EdgeOut): Promise<void> {
  if (edgeDrawer.saving) return
  await executeGuardedImpact(
    {
      title: '删除关联关系',
      actionLabel: '确认删除关联关系',
      targetName: `${objectLabel(edge.left_obj_id)} → ${objectLabel(edge.right_obj_id)}`,
      nodeType: 'DATA_OBJECT',
      nodeId: edge.left_obj_id,
    },
    async () => {
      if (edgeDrawer.saving) return
      edgeDrawer.saving = true
      edgeDrawer.error = ''
      try {
        await api.deleteEdge(edge.edge_id)
        showToast('关联关系已删除')
        edgeDrawer.open = false
        await loadAll()
      } catch (error) {
        edgeDrawer.error = errorMessage(error)
      } finally {
        edgeDrawer.saving = false
      }
    },
  )
}

/* ----------------------------- 业务域管理 ----------------------------- */

const domainModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    domain_id: '',
    domain_name: '',
    entity_name: '',
    description: '',
    prompt_hints: '',
    status: 'ACTIVE',
  },
})

function openDomainModal(domain?: DomainOut): void {
  domainModal.error = ''
  if (domain) {
    domainModal.mode = 'edit'
    domainModal.form.domain_id = domain.domain_id
    domainModal.form.domain_name = domain.domain_name
    domainModal.form.entity_name = domain.entity_name || ''
    domainModal.form.description = domain.description || ''
    domainModal.form.prompt_hints = domain.prompt_hints || ''
    domainModal.form.status = domain.status || 'ACTIVE'
  } else {
    domainModal.mode = 'create'
    domainModal.form.domain_id = ''
    domainModal.form.domain_name = ''
    domainModal.form.entity_name = ''
    domainModal.form.description = ''
    domainModal.form.prompt_hints = ''
    domainModal.form.status = 'ACTIVE'
  }
  domainModal.open = true
}

async function saveDomain(): Promise<void> {
  if (domainModal.saving) return
  domainModal.error = ''
  domainModal.saving = true
  try {
    const domainId = domainModal.form.domain_id.trim()
    const domainName = domainModal.form.domain_name.trim()
    if (!domainId) throw new Error('业务域 ID 不能为空')
    if (!domainName) throw new Error('业务域名称不能为空')
    if (domainModal.mode === 'create') {
      const payload: DomainCreate = {
        domain_id: domainId,
        domain_name: domainName,
        entity_name: domainModal.form.entity_name.trim(),
        description: domainModal.form.description.trim(),
        prompt_hints: domainModal.form.prompt_hints.trim(),
        status: domainModal.form.status,
      }
      await api.createDomain(payload)
      showToast('业务域已创建，已同步至 cokeai')
    } else {
      const payload: DomainUpdate = {
        domain_name: domainName,
        entity_name: domainModal.form.entity_name.trim(),
        description: domainModal.form.description.trim(),
        prompt_hints: domainModal.form.prompt_hints.trim(),
        status: domainModal.form.status,
      }
      await api.updateDomain(domainId, payload)
      showToast('业务域已更新，已同步至 cokeai')
    }
    domainModal.open = false
    await loadAll()
  } catch (error) {
    domainModal.error = errorMessage(error)
  } finally {
    domainModal.saving = false
  }
}

async function deleteDomain(domain: DomainOut): Promise<void> {
  if (!window.confirm(`确认删除业务域「${domain.domain_name}」？关联 Few-Shot 将级联删除。`)) return
  try {
    await api.deleteDomain(domain.domain_id)
    showToast('业务域已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 动态 Few-Shot ----------------------------- */

const fewShotModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    shot_id: '',
    domain_id: 'dom_product',
    question: '',
    dsl_json_text: '',
    note: '',
    status: 'ACTIVE',
  },
})

function openFewShotModal(shot?: FewShotOut): void {
  fewShotModal.error = ''
  if (shot) {
    fewShotModal.mode = 'edit'
    fewShotModal.form.shot_id = shot.shot_id
    fewShotModal.form.domain_id = shot.domain_id
    fewShotModal.form.question = shot.question
    fewShotModal.form.dsl_json_text = JSON.stringify(shot.dsl_json || {}, null, 2)
    fewShotModal.form.note = shot.note || ''
    fewShotModal.form.status = shot.status || 'ACTIVE'
  } else {
    fewShotModal.mode = 'create'
    fewShotModal.form.shot_id = ''
    fewShotModal.form.domain_id =
      domainFilter.value || domains.value[0]?.domain_id || 'dom_product'
    fewShotModal.form.question = ''
    fewShotModal.form.dsl_json_text = '{\n  "status": "READY",\n  "select": []\n}'
    fewShotModal.form.note = ''
    fewShotModal.form.status = 'ACTIVE'
  }
  fewShotModal.open = true
}

function parseDslJson(text: string): Record<string, unknown> {
  const trimmed = text.trim()
  if (!trimmed) throw new Error('DSL JSON 不能为空')
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('DSL JSON 不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('DSL JSON 必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

async function saveFewShot(): Promise<void> {
  if (fewShotModal.saving) return
  fewShotModal.error = ''
  fewShotModal.saving = true
  try {
    const question = fewShotModal.form.question.trim()
    if (!question) throw new Error('样例问题不能为空')
    if (!fewShotModal.form.domain_id) throw new Error('请选择所属业务域')
    const dslJson = parseDslJson(fewShotModal.form.dsl_json_text)
    if (fewShotModal.mode === 'create') {
      const shotId = fewShotModal.form.shot_id.trim()
      const payload: FewShotCreate = {
        shot_id: shotId || null,
        domain_id: fewShotModal.form.domain_id,
        question,
        dsl_json: dslJson,
        note: fewShotModal.form.note.trim(),
        status: fewShotModal.form.status,
      }
      await api.createFewShot(payload)
      showToast('Few-Shot 样例已创建，已同步至 cokeai')
    } else {
      const payload: FewShotUpdate = {
        domain_id: fewShotModal.form.domain_id,
        question,
        dsl_json: dslJson,
        note: fewShotModal.form.note.trim(),
        status: fewShotModal.form.status,
      }
      await api.updateFewShot(fewShotModal.form.shot_id, payload)
      showToast('Few-Shot 样例已更新')
    }
    fewShotModal.open = false
    await loadAll()
  } catch (error) {
    fewShotModal.error = errorMessage(error)
  } finally {
    fewShotModal.saving = false
  }
}

async function deleteFewShot(shot: FewShotOut): Promise<void> {
  if (!window.confirm(`确认删除 Few-Shot 样例「${shot.shot_id}」？`)) return
  try {
    await api.deleteFewShot(shot.shot_id)
    showToast('Few-Shot 样例已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 实体对齐配置 ----------------------------- */

const entityModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    entity_index_key: '',
    domain_id: 'dom_product',
    display_name: '',
    source_object_id: '',
    code_col: '',
    name_col: '',
    alias_cols_text: '',
    target_code_pool_id: '',
    status: 'ACTIVE',
  },
})

function openEntityModal(config?: EntityConfigOut): void {
  entityModal.error = ''
  if (config) {
    entityModal.mode = 'edit'
    entityModal.form.entity_index_key = config.entity_index_key
    entityModal.form.domain_id = config.domain_id || 'dom_product'
    entityModal.form.display_name = config.display_name
    entityModal.form.source_object_id = config.source_object_id
    entityModal.form.code_col = config.code_col
    entityModal.form.name_col = config.name_col
    entityModal.form.alias_cols_text = (config.alias_cols || []).join(', ')
    entityModal.form.target_code_pool_id = config.target_code_pool_id
    entityModal.form.status = config.status || 'ACTIVE'
  } else {
    entityModal.mode = 'create'
    entityModal.form.entity_index_key = ''
    entityModal.form.domain_id =
      domainFilter.value || domains.value[0]?.domain_id || 'dom_product'
    entityModal.form.display_name = ''
    entityModal.form.source_object_id = objects.value[0]?.obj_id || ''
    entityModal.form.code_col = ''
    entityModal.form.name_col = ''
    entityModal.form.alias_cols_text = ''
    entityModal.form.target_code_pool_id = pools.value[0]?.pool_id || ''
    entityModal.form.status = 'ACTIVE'
  }
  entityModal.open = true
}

function parseAliasCols(text: string): string[] {
  return Array.from(
    new Set(
      text
        .split(/[,，\n]/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  )
}

async function saveEntityConfig(): Promise<void> {
  if (entityModal.saving) return
  entityModal.error = ''
  entityModal.saving = true
  try {
    const key = entityModal.form.entity_index_key.trim()
    const displayName = entityModal.form.display_name.trim()
    if (!key) throw new Error('实体索引键不能为空')
    if (!displayName) throw new Error('实体显示名称不能为空')
    if (!entityModal.form.source_object_id) throw new Error('请选择来源数据对象')
    if (!entityModal.form.code_col.trim() || !entityModal.form.name_col.trim()) {
      throw new Error('编码列与名称列均不能为空')
    }
    if (!entityModal.form.target_code_pool_id) throw new Error('请选择目标编码字段池')
    const basePayload = {
      domain_id: entityModal.form.domain_id || 'dom_product',
      display_name: displayName,
      source_object_id: entityModal.form.source_object_id,
      code_col: entityModal.form.code_col.trim(),
      name_col: entityModal.form.name_col.trim(),
      alias_cols: parseAliasCols(entityModal.form.alias_cols_text),
      target_code_pool_id: entityModal.form.target_code_pool_id,
      status: entityModal.form.status,
    }
    if (entityModal.mode === 'create') {
      const payload: EntityConfigCreate = { entity_index_key: key, ...basePayload }
      await api.createEntity(payload)
      showToast('实体对齐配置已创建，已同步 ES 索引')
    } else {
      const payload: EntityConfigUpdate = basePayload
      await api.updateEntity(key, payload)
      showToast('实体对齐配置已更新')
    }
    entityModal.open = false
    await loadAll()
  } catch (error) {
    entityModal.error = errorMessage(error)
  } finally {
    entityModal.saving = false
  }
}

async function deleteEntityConfig(config: EntityConfigOut): Promise<void> {
  if (!window.confirm(`确认删除实体对齐配置「${config.entity_index_key}」？`)) return
  try {
    await api.deleteEntity(config.entity_index_key)
    showToast('实体对齐配置已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 多数据源管理 ----------------------------- */

const DEFAULT_DATASOURCE_PORTS: Record<string, number> = {
  postgres: 5432,
  mysql: 3306,
  clickhouse: 8123,
}

function datasourceLabel(dsId?: string | null): string {
  if (!dsId) return '默认数据仓库'
  const found = datasources.value.find((item) => item.ds_id === dsId)
  return found ? `${found.ds_name}（${found.dialect}）` : dsId
}

const DIALECT_LABELS: Record<string, string> = {
  postgres: 'PostgreSQL',
  mysql: 'MySQL',
  clickhouse: 'ClickHouse',
}

function dialectKey(dialect?: string | null): string {
  return String(dialect || 'postgres').trim().toLowerCase()
}

function dialectLabel(dialect?: string | null): string {
  const key = dialectKey(dialect)
  return DIALECT_LABELS[key] || key
}

function dialectBadgeClass(dialect?: string | null): string {
  const key = dialectKey(dialect)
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

const datasourceModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    ds_id: '',
    ds_name: '',
    dialect: 'postgres',
    host: '',
    port: 5432,
    database_name: '',
    username: '',
    password: '',
    extra_params_text: '{}',
    is_default: false,
    status: 'ACTIVE',
  },
})

const testingDs = reactive<Record<string, boolean>>({})

function onDatasourceDialectChange(): void {
  const nextPort = DEFAULT_DATASOURCE_PORTS[datasourceModal.form.dialect]
  if (nextPort) datasourceModal.form.port = nextPort
}

function openDatasourceModal(ds?: DatasourceOut): void {
  datasourceModal.error = ''
  if (ds) {
    datasourceModal.mode = 'edit'
    datasourceModal.form.ds_id = ds.ds_id
    datasourceModal.form.ds_name = ds.ds_name
    datasourceModal.form.dialect = ds.dialect || 'postgres'
    datasourceModal.form.host = ds.host
    datasourceModal.form.port = ds.port
    datasourceModal.form.database_name = ds.database_name
    datasourceModal.form.username = ds.username
    datasourceModal.form.password = ''
    datasourceModal.form.extra_params_text = JSON.stringify(ds.extra_params_json || {}, null, 2)
    datasourceModal.form.is_default = Boolean(ds.is_default)
    datasourceModal.form.status = ds.status || 'ACTIVE'
  } else {
    datasourceModal.mode = 'create'
    datasourceModal.form.ds_id = ''
    datasourceModal.form.ds_name = ''
    datasourceModal.form.dialect = 'postgres'
    datasourceModal.form.host = ''
    datasourceModal.form.port = 5432
    datasourceModal.form.database_name = ''
    datasourceModal.form.username = ''
    datasourceModal.form.password = ''
    datasourceModal.form.extra_params_text = '{}'
    datasourceModal.form.is_default = false
    datasourceModal.form.status = 'ACTIVE'
  }
  datasourceModal.open = true
}

function parseExtraParams(text: string): Record<string, unknown> {
  const trimmed = text.trim()
  if (!trimmed) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('扩展参数不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('扩展参数必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

async function saveDatasource(): Promise<void> {
  if (datasourceModal.saving) return
  datasourceModal.error = ''
  datasourceModal.saving = true
  try {
    const form = datasourceModal.form
    const dsId = form.ds_id.trim()
    const dsName = form.ds_name.trim()
    const host = form.host.trim()
    const databaseName = form.database_name.trim()
    const username = form.username.trim()
    if (!dsId) throw new Error('数据源 ID 不能为空')
    if (!dsName) throw new Error('数据源名称不能为空')
    if (!host) throw new Error('主机地址不能为空')
    if (!databaseName) throw new Error('数据库名不能为空')
    if (!username) throw new Error('用户名不能为空')
    const port = Number(form.port)
    if (!Number.isFinite(port) || port < 1 || port > 65535) {
      throw new Error('端口必须在 1~65535 之间')
    }
    const extraParams = parseExtraParams(form.extra_params_text)
    if (datasourceModal.mode === 'create') {
      const payload: DatasourceCreate = {
        ds_id: dsId,
        ds_name: dsName,
        dialect: form.dialect,
        host,
        port,
        database_name: databaseName,
        username,
        password: form.password,
        extra_params_json: extraParams,
        is_default: form.is_default,
        status: form.status,
      }
      await api.createDatasource(payload)
      showToast('数据源已创建，凭证已使用 Fernet 加密落库')
    } else {
      const payload: DatasourceUpdate = {
        ds_name: dsName,
        dialect: form.dialect,
        host,
        port,
        database_name: databaseName,
        username,
        extra_params_json: extraParams,
        is_default: form.is_default,
        status: form.status,
      }
      if (form.password.trim()) payload.password = form.password
      await api.updateDatasource(dsId, payload)
      showToast('数据源已更新')
    }
    datasourceModal.open = false
    await loadAll()
  } catch (error) {
    datasourceModal.error = errorMessage(error)
  } finally {
    datasourceModal.saving = false
  }
}

async function testDatasource(ds: DatasourceOut): Promise<void> {
  if (testingDs[ds.ds_id]) return
  testingDs[ds.ds_id] = true
  try {
    const result = await api.testDatasource(ds.ds_id)
    if (result.success) {
      showToast(
        `「${ds.ds_name}」连通性测试通过：${result.message}${
          result.latency_ms !== null && result.latency_ms !== undefined
            ? `（${result.latency_ms} ms）`
            : ''
        }`,
      )
    } else {
      showToast(`「${ds.ds_name}」连通性测试失败：${result.message || result.error || '未知错误'}`, 'error')
    }
  } catch (error) {
    showToast(`连通性测试失败：${errorMessage(error)}`, 'error')
  } finally {
    testingDs[ds.ds_id] = false
  }
}

async function deleteDatasource(ds: DatasourceOut): Promise<void> {
  if (!window.confirm(`确认删除数据源「${ds.ds_name}」？`)) return
  try {
    await api.deleteDatasource(ds.ds_id)
    showToast('数据源已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="元数据配置后台"
      description="所有选表、字段映射与枚举翻译均由元数据库动态驱动；RLS 与敏感列脱敏策略已统一迁入「治理与安全中心 → 安全与权限策略」。语义字段变更后自动热刷新 cokeai 召回索引。"
    >
      <div class="flex flex-wrap items-center gap-2">
        <label class="text-xs font-medium text-slate-500">业务域筛选</label>
        <select
          v-model="domainFilter"
          class="h-9 rounded-lg border border-slate-200 bg-white px-2.5 text-xs text-slate-700 shadow-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
        >
          <option value="">全部业务域</option>
          <option
          v-for="domain in domains"
          :key="domain.domain_id"
          :value="domain.domain_id"
        >
          {{ domain.domain_name }}（{{ domain.domain_id }}）
        </option>
        </select>
        <button
          class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
          @click="wizardOpen = true"
        >
          + 向导式新建专题
        </button>
        <button
          class="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs font-medium text-indigo-700 shadow-sm transition hover:bg-indigo-100 disabled:cursor-not-allowed disabled:opacity-50"
          :disabled="syncingAi"
          @click="syncAiIndex"
        >
          <svg
            class="h-3.5 w-3.5"
            :class="syncingAi ? 'spin' : ''"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              d="M4 4v5h5M20 20v-5h-5M5.6 9A7 7 0 0119 8M18.4 15A7 7 0 015 16"
            />
          </svg>
          {{ syncingAi ? '同步中…' : '手动触发 AI 索引全量同步' }}
        </button>
        <button
          class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm hover:text-blue-700"
          @click="loadAll"
        >
          <svg
            class="h-3.5 w-3.5"
            :class="loading ? 'spin' : ''"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
          >
            <path
              stroke-linecap="round"
              stroke-linejoin="round"
              d="M4 4v5h5M20 20v-5h-5M5.6 9A7 7 0 0119 8M18.4 15A7 7 0 015 16"
            />
          </svg>
          刷新元数据
        </button>
      </div>
    </PageHeader>

    <div class="inline-flex max-w-full gap-1 overflow-x-auto rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'pools' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'pools'"
      >
        语义字段管理
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'objects' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'objects'"
      >
        数据对象管理
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'topology' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'topology'"
      >
        对象关联关系
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'domains' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'domains'"
      >
        业务域管理
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'few_shots' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'few_shots'"
      >
        Few-Shot 样例管理
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'entities' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'entities'"
      >
        实体对齐配置
      </button>
      <button
        class="whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
        :class="subTab === 'datasources' ? 'bg-blue-600 text-white shadow-sm' : 'text-slate-600 hover:bg-slate-100'"
        @click="subTab = 'datasources'"
      >
        数据源管理
      </button>
    </div>

    <!-- 字段池 -->
    <div v-if="subTab === 'pools'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            语义字段列表
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ filteredPools.length }} 个</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">维护单表语义字段、跨表公共字段池与衍生公式池的名称、同义词、聚合口径；敏感列脱敏策略请前往「安全与权限策略」配置。</p>
        </div>
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openPoolModal()"
        >
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新增语义字段
        </button>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">语义字段</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">口径锁</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">同义词</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">枚举字典</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">时间轴</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="pool in filteredPools" :key="pool.pool_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[220px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ pool.pool_name }}</div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ pool.pool_id }}</div>
                <div v-if="pool.pool_desc" class="mt-1 max-w-xs text-[11px] leading-relaxed text-slate-500">
                  {{ pool.pool_desc }}
                </div>
                <div class="mt-1.5 flex flex-wrap gap-1 text-[10px]">
                  <span
                    class="rounded border px-1.5 py-0.5 font-medium"
                    :class="
                      pool.pool_kind === 'FORMULA'
                        ? 'border-indigo-200 bg-indigo-50 text-indigo-700'
                        : 'border-slate-200 bg-slate-50 text-slate-500'
                    "
                  >
                    {{ pool.pool_kind === 'FORMULA' ? '衍生公式池' : '基础池' }}
                  </span>
                  <span class="rounded border border-teal-100 bg-teal-50 px-1.5 py-0.5 text-teal-700">
                    {{ additivityLabel(pool.additivity) }}
                  </span>
                  <span v-if="pool.domain_id" class="rounded border border-violet-100 bg-violet-50 px-1.5 py-0.5 text-violet-700">
                    {{ pool.domain_id }}
                  </span>
                  <span v-if="pool.entity_index_key" class="rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 font-mono text-amber-700">
                    实体 {{ pool.entity_index_key }}
                  </span>
                  <span
                    v-if="pool.masking_rule && pool.masking_rule !== 'NONE'"
                    class="rounded border border-rose-200 bg-rose-50 px-1.5 py-0.5 font-medium text-rose-700"
                  >
                    脱敏 {{ pool.masking_rule }}
                  </span>
                </div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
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
              </td>
              <td class="min-w-[180px] px-4 py-3">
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
              <td class="min-w-[200px] px-4 py-3">
                <code
                  v-if="pool.enum_values"
                  class="inline-block rounded-lg border border-indigo-100 bg-indigo-50 px-2 py-1 text-[11px] leading-relaxed text-indigo-700"
                >
                  {{ formatEnumDict(pool.enum_values) }}
                </code>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td
                class="whitespace-nowrap px-4 py-3 text-xs"
                :class="pool.is_time_axis ? 'font-medium text-emerald-700' : 'text-slate-400'"
              >
                {{ pool.is_time_axis ? '是' : '否' }}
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
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openPoolModal(pool)">
                  编辑
                </button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deletePool(pool)">
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="filteredPools.length === 0">
              <td colspan="7" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无语义字段数据' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 数据对象 -->
    <div v-if="subTab === 'objects'" class="space-y-3">
      <p class="text-xs leading-relaxed text-slate-500">
        数据对象对应只读数仓物理表或 SQL 模板，保存前会执行 EXPLAIN 预检；健康状态用于熔断与故障转移。
      </p>
      <div class="flex justify-end">
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openObjectModal()"
        >
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新增数据对象
        </button>
      </div>
      <div
        v-if="lastSavedObjectId"
        class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-blue-200 bg-blue-50/70 px-4 py-3 text-xs text-blue-800"
      >
        <div class="flex items-center gap-2">
          <span class="font-semibold">保存成功：</span>
          <span>数据对象「{{ lastSavedObjectName || lastSavedObjectId }}」已通过显式字段合规校验。</span>
        </div>
        <button
          type="button"
          :disabled="importingObjectId === lastSavedObjectId"
          class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
          @click="importAndOpenSemanticStudio(lastSavedObjectId, lastSavedObjectName)"
        >
          {{ importingObjectId === lastSavedObjectId ? '导入中…' : '一键导入语义字段并开始配置' }}
        </button>
      </div>
      <div
        v-if="filteredObjects.length === 0"
        class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400"
      >
        {{ loading ? '加载中…' : '暂无数据对象' }}
      </div>
      <div
        v-for="obj in filteredObjects"
        :key="obj.obj_id"
        class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card"
      >
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="text-base font-semibold text-slate-900">{{ obj.obj_name }}</h3>
              <span class="rounded-md border border-blue-100 bg-blue-50 px-1.5 py-0.5 font-mono text-[11px] text-blue-600">
                {{ obj.obj_id }}
              </span>
              <span
                class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                :class="
                  obj.status === 'ACTIVE'
                    ? 'bg-emerald-50 text-emerald-700'
                    : 'bg-slate-100 text-slate-500'
                "
              >
                {{ obj.status }}
              </span>
            </div>
            <p v-if="obj.obj_desc" class="mt-1 text-xs text-slate-500">{{ obj.obj_desc }}</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <button
              class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 transition hover:border-blue-300 hover:bg-blue-100 disabled:cursor-not-allowed disabled:opacity-50"
              :disabled="importingObjectId === obj.obj_id"
              @click="importAndOpenSemanticStudio(obj.obj_id, obj.obj_name)"
            >
              {{ importingObjectId === obj.obj_id ? '导入中…' : '一键导入语义字段并开始配置' }}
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
            <div class="text-[10px] text-slate-500">层级权重</div>
            <div class="mt-0.5 font-medium text-slate-700">{{ obj.layer_weight }}</div>
          </div>
          <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
            <div class="text-[10px] text-slate-500">最新就绪日</div>
            <div class="mt-0.5 font-medium text-slate-700">{{ obj.latest_biz_date || '-' }}</div>
          </div>
          <div class="rounded-xl border border-slate-100 bg-slate-50 px-3 py-2">
            <div class="text-[10px] text-slate-500">RLS 策略</div>
            <div class="mt-0.5 break-all font-mono text-slate-700">{{ obj.rls_policy_key || '-' }}</div>
          </div>
        </div>
        <div class="mt-3">
          <div class="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">SQL Template</div>
          <pre
            class="custom-scrollbar overflow-x-auto rounded-xl bg-slate-900 p-3 text-xs leading-relaxed text-slate-100"
          >{{ obj.sql_template }}</pre>
        </div>
      </div>
    </div>

    <!-- 映射与关联拓扑 -->
    <div v-if="subTab === 'topology'" class="space-y-4">
      <p class="text-xs leading-relaxed text-slate-500">
        配置字段池到数据对象的物理列映射（同一字段池仅允许一条主映射）以及对象间关联边与基数，用于确定性路由寻路。
      </p>
      <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
          <div class="text-sm font-semibold text-slate-800">字段池映射（主映射 / 副映射）</div>
          <button
            class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
            @click="openMappingModal"
          >
            <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path stroke-linecap="round" d="M12 5v14M5 12h14" />
            </svg>
            新增映射
          </button>
        </div>
        <div class="custom-scrollbar overflow-x-auto">
          <table class="min-w-full text-sm">
            <thead class="bg-slate-50 text-slate-600">
              <tr>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">字段池</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">主映射（is_primary=true）</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">副映射</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="group in mappingGroups" :key="group.pool_id" class="align-top hover:bg-slate-50/60">
                <td class="px-4 py-3">
                  <div class="font-medium text-slate-800">{{ group.pool_name }}</div>
                  <div class="font-mono text-[11px] text-blue-600">{{ group.pool_id }}</div>
                </td>
                <td class="min-w-[240px] px-4 py-3">
                  <div class="flex flex-wrap gap-1.5">
                    <span
                      v-for="m in group.primary"
                      :key="m.mapping_id"
                      class="inline-flex items-center gap-1.5 rounded-md border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                    >
                      {{ formatMapping(m) }}
                      <button
                        class="text-emerald-600 hover:text-rose-600"
                        title="删除映射"
                        @click="deleteMapping(m)"
                      >
                        ×
                      </button>
                    </span>
                  </div>
                  <span v-if="group.primary.length === 0" class="text-xs text-rose-500">缺少主映射</span>
                </td>
                <td class="min-w-[240px] px-4 py-3">
                  <div class="flex flex-wrap gap-1.5">
                    <span
                      v-for="m in group.secondary"
                      :key="m.mapping_id"
                      class="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600"
                    >
                      {{ formatMapping(m) }}
                      <button
                        class="text-slate-500 hover:text-rose-600"
                        title="删除映射"
                        @click="deleteMapping(m)"
                      >
                        ×
                      </button>
                    </span>
                    <span v-if="group.secondary.length === 0" class="text-xs text-slate-400">-</span>
                  </div>
                </td>
                <td class="whitespace-nowrap px-4 py-3 text-right">
                  <button class="text-xs font-medium text-blue-600 hover:text-blue-800" @click="openMappingModal">
                    添加
                  </button>
                </td>
              </tr>
              <tr v-if="mappingGroups.length === 0">
                <td colspan="4" class="px-4 py-8 text-center text-sm text-slate-400">暂无字段池映射</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
          <div>
            <div class="text-sm font-semibold text-slate-800">对象关联关系（meta_join_edge）</div>
            <p class="mt-0.5 text-xs text-slate-500">
              默认可视化画布拖拽连线编排 JOIN 关系；点击连线可在右侧抽屉结构化配置基数、关联键与业务人话解释。
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <div class="inline-flex rounded-xl border border-slate-200 bg-slate-50 p-0.5">
              <button
                type="button"
                class="rounded-lg px-3 py-1.5 text-xs font-medium transition"
                :class="
                  relationViewMode === 'canvas'
                    ? 'bg-white text-blue-700 shadow-sm'
                    : 'text-slate-500 hover:text-slate-700'
                "
                @click="relationViewMode = 'canvas'"
              >
                可视化画布
              </button>
              <button
                type="button"
                class="rounded-lg px-3 py-1.5 text-xs font-medium transition"
                :class="
                  relationViewMode === 'list'
                    ? 'bg-white text-blue-700 shadow-sm'
                    : 'text-slate-500 hover:text-slate-700'
                "
                @click="relationViewMode = 'list'"
              >
                列表视图
              </button>
            </div>
            <button
              v-if="relationViewMode === 'list'"
              class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
              @click="openEdgeModal"
            >
              <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path stroke-linecap="round" d="M12 5v14M5 12h14" />
              </svg>
              新增拓扑边
            </button>
          </div>
        </div>

        <div v-if="relationViewMode === 'canvas'" class="p-3">
          <ObjectRelationCanvas
            :objects="objects"
            :edges="edges"
            :datasources="datasources"
            :object-columns="objectColumns"
            @create-edge="openCreateEdgeDrawer"
            @edit-edge="openEditEdgeDrawer"
          />
        </div>

        <div v-else class="custom-scrollbar overflow-x-auto">
          <table class="min-w-full text-sm">
            <thead class="bg-slate-50 text-slate-600">
              <tr>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">左对象</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">右对象</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">基数 / 连接</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">关联条件</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">关系简述</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">说明</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr v-for="edge in edges" :key="edge.edge_id" class="hover:bg-slate-50/60">
                <td class="px-4 py-3">
                  <div class="font-medium text-slate-800">{{ objectLabel(edge.left_obj_id) }}</div>
                  <div class="font-mono text-[11px] text-blue-600">{{ edge.left_obj_id }}</div>
                </td>
                <td class="px-4 py-3">
                  <div class="font-medium text-slate-800">{{ objectLabel(edge.right_obj_id) }}</div>
                  <div class="font-mono text-[11px] text-blue-600">{{ edge.right_obj_id }}</div>
                </td>
                <td class="whitespace-nowrap px-4 py-3">
                  <span
                    class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                    :class="
                      edge.cardinality === 'N:M'
                        ? 'border-violet-200 bg-violet-50 text-violet-700'
                        : 'border-indigo-200 bg-indigo-50 text-indigo-700'
                    "
                  >
                    {{ edge.cardinality }}
                  </span>
                  <span class="ml-1 text-[11px] text-slate-400">
                    {{ edge.join_type === 'INNER' ? 'INNER JOIN' : 'LEFT JOIN' }}
                  </span>
                </td>
                <td class="min-w-[220px] px-4 py-3">
                  <code class="inline-block rounded-lg bg-slate-100 px-2 py-1 text-[11px] text-slate-700">
                    {{ formatJoinKeys(edge.join_keys) }}
                  </code>
                </td>
                <td class="min-w-[140px] px-4 py-3">
                  <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] text-slate-600">
                    {{ edge.relation_label || '关联关系' }}
                  </span>
                </td>
                <td class="min-w-[180px] px-4 py-3 text-xs text-slate-500">{{ edge.description || '-' }}</td>
                <td class="whitespace-nowrap px-4 py-3 text-right">
                  <button
                    class="mr-2 text-xs font-medium text-blue-600 hover:text-blue-800"
                    @click="openEditEdgeDrawer(edge)"
                  >
                    编辑
                  </button>
                  <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteEdge(edge)">
                    删除
                  </button>
                </td>
              </tr>
              <tr v-if="edges.length === 0">
                <td colspan="7" class="px-4 py-8 text-center text-sm text-slate-400">暂无关联边</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- 业务域管理 -->
    <div v-if="subTab === 'domains'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            业务域列表
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ domains.length }} 个</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">按业务域隔离字段池、Few-Shot 样例与提示词提示，支撑跨域扩展与零代码接入。</p>
        </div>
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openDomainModal()"
        >
          新增业务域
        </button>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">业务域</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">核心实体</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">领域口径 / 黑话提示</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="domain in domains" :key="domain.domain_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[200px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ domain.domain_name }}</div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ domain.domain_id }}</div>
                <div v-if="domain.description" class="mt-1 text-[11px] text-slate-500">{{ domain.description }}</div>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-xs text-slate-700">{{ domain.entity_name || '-' }}</td>
              <td class="min-w-[260px] px-4 py-3 text-xs leading-relaxed text-slate-600">{{ domain.prompt_hints || '-' }}</td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="domain.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                  {{ domain.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openDomainModal(domain)">编辑</button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteDomain(domain)">删除</button>
              </td>
            </tr>
            <tr v-if="domains.length === 0">
              <td colspan="5" class="px-4 py-10 text-center text-sm text-slate-400">暂无业务域</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Few-Shot 样例管理 -->
    <div v-if="subTab === 'few_shots'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            Few-Shot 样例列表
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ filteredFewShots.length }} 条</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">按业务域维护高质量问句与标准 DSL 示例，召回后动态注入提示词以提升解析准确率。</p>
        </div>
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openFewShotModal()"
        >
          新增 Few-Shot 样例
        </button>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">样例 ID / 业务域</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">示例问题</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">DSL JSON</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">备注</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="shot in filteredFewShots" :key="shot.shot_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[160px] px-4 py-3">
                <div class="font-mono text-[11px] text-blue-600">{{ shot.shot_id }}</div>
                <div class="mt-0.5 text-xs text-slate-600">{{ shot.domain_id }}</div>
              </td>
              <td class="min-w-[220px] px-4 py-3 text-xs leading-relaxed text-slate-800">{{ shot.question }}</td>
              <td class="min-w-[260px] px-4 py-3">
                <pre class="custom-scrollbar max-h-28 max-w-md overflow-auto rounded-lg bg-slate-900 p-2 font-mono text-[10px] leading-relaxed text-emerald-200">{{ JSON.stringify(shot.dsl_json || {}, null, 2) }}</pre>
              </td>
              <td class="min-w-[140px] px-4 py-3 text-xs text-slate-500">{{ shot.note || '-' }}</td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="shot.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                  {{ shot.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openFewShotModal(shot)">编辑</button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteFewShot(shot)">删除</button>
              </td>
            </tr>
            <tr v-if="filteredFewShots.length === 0">
              <td colspan="6" class="px-4 py-10 text-center text-sm text-slate-400">暂无 Few-Shot 样例</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 实体对齐配置 -->
    <div v-if="subTab === 'entities'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            实体索引配置
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ filteredEntityConfigs.length }} 个</span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">配置实体编码/名称/别名字段与目标编码字段池，触发多候选时自动进入人工消歧。</p>
        </div>
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openEntityModal()"
        >
          新增实体配置
        </button>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">实体索引键</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">显示名 / 业务域</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">来源对象</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">编码列 / 名称列 / 别名列</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">目标编码字段池</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="config in filteredEntityConfigs" :key="config.entity_index_key" class="align-top hover:bg-slate-50/60">
              <td class="px-4 py-3 font-mono text-[11px] text-blue-600">{{ config.entity_index_key }}</td>
              <td class="min-w-[140px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ config.display_name }}</div>
                <div class="text-[11px] text-slate-500">{{ config.domain_id }}</div>
              </td>
              <td class="px-4 py-3 font-mono text-[11px] text-slate-700">{{ config.source_object_id }}</td>
              <td class="px-4 py-3 font-mono text-[11px] text-slate-600">
                {{ config.code_col }} / {{ config.name_col }} / {{ (config.alias_cols || []).join(', ') || '-' }}
              </td>
              <td class="px-4 py-3 font-mono text-[11px] text-slate-700">{{ config.target_code_pool_id }}</td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="rounded-full px-2 py-0.5 text-[11px] font-medium" :class="config.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'">
                  {{ config.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openEntityModal(config)">编辑</button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteEntityConfig(config)">删除</button>
              </td>
            </tr>
            <tr v-if="filteredEntityConfigs.length === 0">
              <td colspan="7" class="px-4 py-10 text-center text-sm text-slate-400">暂无实体对齐配置</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 多数据源管理 -->
    <div v-if="subTab === 'datasources'" class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            数据源列表
            <span class="ml-1 text-xs font-normal text-slate-400">共 {{ datasources.length }} 个</span>
          </div>
          <div class="mt-0.5 text-xs text-slate-500">
            支持 PostgreSQL / MySQL / ClickHouse 只读连接池；密码使用 Fernet 加密，接口与界面均不回显明文。
          </div>
        </div>
        <button
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openDatasourceModal()"
        >
          <svg class="h-3.5 w-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" d="M12 5v14M5 12h14" />
          </svg>
          新增数据源
        </button>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">数据源</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">连接地址</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">凭证</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="ds in datasources" :key="ds.ds_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[200px] px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-slate-800">{{ ds.ds_name }}</span>
                  <span
                    v-if="ds.is_default"
                    class="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700"
                  >
                    默认
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ ds.ds_id }}</div>
                <span
                  class="mt-1 inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                  :class="dialectBadgeClass(ds.dialect)"
                >
                  {{ dialectLabel(ds.dialect) }}
                </span>
              </td>
              <td class="min-w-[200px] px-4 py-3">
                <div class="font-mono text-[11px] text-slate-700">
                  {{ ds.host }}:{{ ds.port }} / {{ ds.database_name }}
                </div>
                <div class="mt-0.5 text-[11px] text-slate-500">用户：{{ ds.username }}</div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="inline-flex rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                  已加密（不回显）
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="ds.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                >
                  {{ ds.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  class="mr-3 text-xs font-medium text-emerald-600 hover:text-emerald-800 disabled:cursor-not-allowed disabled:opacity-50"
                  :disabled="testingDs[ds.ds_id]"
                  @click="testDatasource(ds)"
                >
                  {{ testingDs[ds.ds_id] ? '测试中…' : '连通性测试' }}
                </button>
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openDatasourceModal(ds)">
                  编辑
                </button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteDatasource(ds)">
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="datasources.length === 0">
              <td colspan="5" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无数据源配置' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 字段池编辑弹窗 -->
    <div
      v-if="poolModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="poolModal.open = false"
    >
      <div
        class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl"
      >
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ poolModal.mode === 'create' ? '新增语义字段' : '编辑语义字段' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="poolModal.open = false">
            &times;
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">语义字段 ID *</label>
              <input
                v-model="poolModal.form.pool_id"
                :disabled="poolModal.mode === 'edit'"
                placeholder="例如 pool_total_asset"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">语义字段名称 *</label>
              <input
                v-model="poolModal.form.pool_name"
                placeholder="例如 总资产"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据类型</label>
              <select
                v-model="poolModal.form.data_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="STRING">STRING</option>
                <option value="NUMBER">NUMBER</option>
                <option value="DATE">DATE</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">单位</label>
              <input
                v-model="poolModal.form.unit"
                placeholder="例如 元 / % / 份"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">口径锁级别</label>
              <select
                v-model="poolModal.form.lock_level"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="SOFT">SOFT（允许单表降级）</option>
                <option value="HARD">HARD（强绑定主映射对象）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="poolModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div class="grid grid-cols-1 gap-3 rounded-xl border border-slate-100 bg-slate-50/70 p-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
              <select
                v-model="poolModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
                <option v-if="!domains.some((d) => d.domain_id === poolModal.form.domain_id)" :value="poolModal.form.domain_id">
                  {{ poolModal.form.domain_id || 'dom_product' }}
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">语义字段类型</label>
              <select
                v-model="poolModal.form.pool_kind"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="BASE">基础池（BASE）</option>
                <option value="FORMULA">衍生公式池（FORMULA）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">可加性</label>
              <select
                v-model="poolModal.form.additivity"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ADDITIVE">完全可加</option>
                <option value="SEMI_ADDITIVE_LAST">时点半可加（期末时点）</option>
                <option value="SEMI_ADDITIVE_AVG">时点平均</option>
                <option value="NON_ADDITIVE">不可加</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">绑定实体索引键</label>
              <select
                v-model="poolModal.form.entity_index_key"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="">不绑定</option>
                <option v-for="config in entityConfigs" :key="config.entity_index_key" :value="config.entity_index_key">
                  {{ config.display_name }}（{{ config.entity_index_key }}）
                </option>
                <option
                  v-if="poolModal.form.entity_index_key && !entityConfigs.some((c) => c.entity_index_key === poolModal.form.entity_index_key)"
                  :value="poolModal.form.entity_index_key"
                >
                  {{ poolModal.form.entity_index_key }}
                </option>
              </select>
            </div>
          </div>
          <div
            v-if="poolModal.form.pool_kind === 'FORMULA'"
            class="space-y-3 rounded-xl border border-indigo-100 bg-indigo-50/60 p-3"
          >
            <div>
              <label class="mb-1 block text-xs font-medium text-indigo-800">公式表达式 *</label>
              <CodeEditor
                v-model="poolModal.form.formula_expr"
                lang="sql"
                placeholder="ROUND(SUM(${pool_used_exposure}) * 100.0 / NULLIF(SUM(${pool_limit_cap}), 0), 2)"
                min-height="88px"
                max-height="180px"
              />
              <div class="mt-1 text-[11px] text-indigo-600">
                使用 <code class="font-mono">${pool_id}</code> 占位符引用基础字段池，保存时会校验依赖存在且无循环依赖。
              </div>
            </div>
            <div>
              <div class="mb-1.5 text-xs font-medium text-indigo-800">公式依赖字段池（可勾选）</div>
              <div v-if="depPoolOptions.length" class="grid max-h-36 grid-cols-1 gap-1 overflow-y-auto sm:grid-cols-2">
                <label
                  v-for="dep in depPoolOptions"
                  :key="dep.pool_id"
                  class="inline-flex items-center gap-1.5 rounded-lg border border-indigo-100 bg-white px-2 py-1 text-[11px] text-slate-700"
                >
                  <input
                    type="checkbox"
                    class="h-3.5 w-3.5 rounded border-slate-300 text-indigo-600"
                    :checked="poolModal.form.formula_deps.includes(dep.pool_id)"
                    @change="toggleFormulaDep(dep.pool_id)"
                  />
                  <span>{{ dep.pool_name }}</span>
                  <span class="font-mono text-indigo-500">{{ dep.pool_id }}</span>
                </label>
              </div>
              <div v-else class="text-[11px] text-indigo-400">暂无可选依赖字段池</div>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">描述</label>
            <input
              v-model="poolModal.form.pool_desc"
              placeholder="字段业务含义说明"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div class="flex items-center gap-2">
            <input
              id="pool-time-axis"
              v-model="poolModal.form.is_time_axis"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <label for="pool-time-axis" class="text-sm text-slate-700">标记为时间轴字段池</label>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">同义词（逗号或换行分隔）</label>
            <input
              v-model="poolModal.form.synonyms_text"
              placeholder="例如：总资产, 资产总计, 规模合计"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">枚举字典（JSON 对象，可留空）</label>
            <CodeEditor
              v-model="poolModal.form.enum_values_text"
              lang="json"
              placeholder='例如：{"权益类": "01", "固收类": "02", "混合类": "03"}'
              min-height="84px"
              max-height="160px"
            />
          </div>
          <div
            v-if="poolModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ poolModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="poolModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="poolModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="savePool"
          >
            {{ poolModal.saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 数据对象编辑弹窗 -->
    <div
      v-if="objectModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="objectModal.open = false"
    >
      <div
        class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-5xl overflow-y-auto rounded-2xl bg-white shadow-2xl"
      >
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ objectModal.mode === 'create' ? '新增数据对象' : '编辑数据对象' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="objectModal.open = false">
            &times;
          </button>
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
                <svg
                  class="h-3.5 w-3.5"
                  :class="objectModal.dryRunLoading ? 'spin' : ''"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                >
                  <path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7" />
                </svg>
                {{ objectModal.dryRunLoading ? '校验中…' : '校验 SQL / Dry-Run 抽列' }}
              </button>
            </div>
            <div
              class="grid grid-cols-1 gap-3"
              :class="objectModal.dryRunResult?.valid ? 'lg:grid-cols-[minmax(0,1fr)_420px]' : 'grid-cols-1'"
            >
              <div class="min-w-0">
                <CodeEditor
                  v-model="objectModal.form.sql_template"
                  lang="sql"
                  placeholder="SELECT * FROM dwd_prod_info"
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
                      {{ datasourceLabel(objectModal.form.datasource_id) }} EXPLAIN / Dry-Run 通过，提取到
                      {{ objectModal.dryRunResult.columns?.length || 0 }} 个物理列
                    </span>
                    <span class="ml-1 text-emerald-600">，可在右侧勾选并一键批量建池。</span>
                  </template>
                  <template v-else>
                    <span class="font-semibold">SQL 语法校验失败：</span>{{ objectModal.dryRunResult.error }}
                  </template>
                </div>
              </div>

              <div
                v-if="objectModal.dryRunResult?.valid"
                class="flex max-h-[460px] flex-col overflow-hidden rounded-xl border border-slate-200 bg-slate-50/60"
              >
                <div class="flex flex-wrap items-center justify-between gap-1.5 border-b border-slate-200 bg-white px-3 py-2">
                  <div>
                    <div class="text-xs font-semibold text-slate-700">物理列清单与一键建池</div>
                    <div class="mt-0.5 text-[10px] text-slate-400">
                      已勾选 {{ selectedObjectBatchCount }} / {{ objectBatchRows.length }} 列
                    </div>
                  </div>
                  <div class="flex items-center gap-2 text-[11px]">
                    <button type="button" class="text-blue-600 hover:underline" @click="toggleAllObjectBatchRows(true)">全选</button>
                    <button type="button" class="text-slate-500 hover:underline" @click="toggleAllObjectBatchRows(false)">取消</button>
                  </div>
                </div>
                <div class="custom-scrollbar min-h-0 flex-1 space-y-2 overflow-y-auto p-2.5">
                  <div
                    v-for="row in objectBatchRows"
                    :key="row.physical_col"
                    class="rounded-lg border border-slate-200 bg-white p-2.5"
                    :class="row.selected ? '' : 'opacity-55'"
                  >
                    <div class="flex items-center justify-between gap-2">
                      <label class="inline-flex min-w-0 items-center gap-1.5">
                        <input
                          v-model="row.selected"
                          type="checkbox"
                          class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600"
                        />
                        <span class="truncate font-mono text-[11px] font-semibold text-slate-700">
                          {{ row.physical_col }}
                        </span>
                      </label>
                      <span class="shrink-0 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-500">
                        {{ row.data_type }}
                      </span>
                    </div>
                    <div class="mt-2 grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                      <div>
                        <label class="mb-0.5 block text-[10px] text-slate-400">中文名</label>
                        <input
                          v-model="row.pool_name"
                          class="w-full rounded-md border border-slate-300 px-2 py-1 text-xs focus:border-blue-500 focus:outline-none"
                        />
                      </div>
                      <div>
                        <label class="mb-0.5 block text-[10px] text-slate-400">聚合规则</label>
                        <select
                          v-model="row.agg_rule"
                          class="w-full rounded-md border border-slate-300 bg-white px-1.5 py-1 text-[11px] focus:border-blue-500 focus:outline-none"
                        >
                          <option v-for="opt in AGG_RULE_OPTIONS" :key="opt.value" :value="opt.value">
                            {{ opt.label }}
                          </option>
                        </select>
                      </div>
                    </div>
                    <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[10px] text-slate-500">
                      <span class="font-mono text-blue-600">{{ row.pool_id }}</span>
                      <div class="flex items-center gap-2">
                        <label class="inline-flex items-center gap-1">
                          <input v-model="row.is_primary" type="checkbox" class="h-3 w-3 rounded border-slate-300 text-blue-600" />
                          主映射
                        </label>
                        <label class="inline-flex items-center gap-1">
                          <input v-model="row.is_time_axis" type="checkbox" class="h-3 w-3 rounded border-slate-300 text-blue-600" />
                          时间轴
                        </label>
                      </div>
                    </div>
                  </div>
                </div>
                <div class="space-y-1.5 border-t border-slate-200 bg-white px-3 py-2.5">
                  <button
                    type="button"
                    :disabled="objectBatchLoading || selectedObjectBatchCount === 0"
                    class="w-full rounded-lg bg-blue-600 px-3 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                    @click="batchCreateObjectPools"
                  >
                    {{ objectBatchLoading ? '批量生成中…' : '一键批量生成字段池与映射' }}
                  </button>
                  <div v-if="objectBatchResult" class="rounded-md border border-emerald-200 bg-emerald-50 px-2 py-1 text-[11px] text-emerald-700">
                    {{ objectBatchResult }}
                  </div>
                  <div v-if="objectBatchError" class="rounded-md border border-rose-200 bg-rose-50 px-2 py-1 text-[11px] text-rose-700">
                    {{ objectBatchError }}
                  </div>
                </div>
              </div>
            </div>
          </div>
          <div
            v-if="objectModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ objectModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="objectModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="objectModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveObject"
          >
            {{ objectModal.saving ? '保存中…' : '保存对象' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 映射弹窗 -->
    <div
      v-if="mappingModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="mappingModal.open = false"
    >
      <div class="fade-in w-full max-w-lg rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">新增字段池映射</h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="mappingModal.open = false">
            &times;
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">字段池 *</label>
            <select
              v-model="mappingModal.form.pool_id"
              class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            >
              <option v-for="pool in pools" :key="pool.pool_id" :value="pool.pool_id">
                {{ pool.pool_name }}（{{ pool.pool_id }}）
              </option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">数据对象 *</label>
            <select
              v-model="mappingModal.form.obj_id"
              class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            >
              <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                {{ obj.obj_name }}（{{ obj.obj_id }}）
              </option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">物理字段名 *</label>
            <input
              v-model="mappingModal.form.field_name"
              placeholder="例如 prod_code"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div class="flex items-center gap-2">
            <input
              id="mapping-primary"
              v-model="mappingModal.form.is_primary"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <label for="mapping-primary" class="text-sm text-slate-700">设为主映射（同一字段池仅允许一条）</label>
          </div>
          <div
            v-if="mappingModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ mappingModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="mappingModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="mappingModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveMapping"
          >
            {{ mappingModal.saving ? '保存中…' : '保存映射' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 拓扑边弹窗 -->
    <div
      v-if="edgeModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="edgeModal.open = false"
    >
      <div
        class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl"
      >
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">新增关联拓扑边</h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="edgeModal.open = false">
            &times;
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">左对象 *</label>
              <select
                v-model="edgeModal.form.left_obj_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                  {{ obj.obj_name }}（{{ obj.obj_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">右对象 *</label>
              <select
                v-model="edgeModal.form.right_obj_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                  {{ obj.obj_name }}（{{ obj.obj_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">关联基数</label>
              <select
                v-model="edgeModal.form.cardinality"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="1:1">1:1</option>
                <option value="1:N">1:N</option>
                <option value="N:1">N:1</option>
                <option value="N:M">N:M</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">说明</label>
              <input
                v-model="edgeModal.form.description"
                placeholder="关联边业务含义说明"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
          </div>
          <div>
            <div class="mb-1.5 flex items-center justify-between">
              <label class="text-xs font-medium text-slate-600">关联键（join_keys）*</label>
              <button
                class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1 text-xs font-medium text-blue-700 hover:bg-blue-100"
                @click="addJoinKey"
              >
                + 添加一组
              </button>
            </div>
            <div class="space-y-2">
              <div
                v-for="(key, idx) in edgeModal.form.join_keys"
                :key="idx"
                class="flex items-center gap-2"
              >
                <input
                  v-model="key.left_field"
                  placeholder="左字段，如 prod_code"
                  class="flex-1 rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
                />
                <span class="text-xs text-slate-400">=</span>
                <input
                  v-model="key.right_field"
                  placeholder="右字段，如 prod_code"
                  class="flex-1 rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
                />
                <button
                  class="text-xs text-rose-500 hover:text-rose-700 disabled:opacity-30"
                  :disabled="edgeModal.form.join_keys.length <= 1"
                  @click="removeJoinKey(idx)"
                >
                  移除
                </button>
              </div>
            </div>
          </div>
          <div
            v-if="edgeModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ edgeModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="edgeModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="edgeModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveEdge"
          >
            {{ edgeModal.saving ? '保存中…' : '保存拓扑边' }}
          </button>
        </div>
      </div>
    </div>
    <!-- Phase 5B：结构化连线配置抽屉 -->
    <RelationEdgeDrawer
      :open="edgeDrawer.open"
      :mode="edgeDrawer.mode"
      :edge="edgeDrawer.edge"
      :left-object="drawerLeftObject"
      :right-object="drawerRightObject"
      :left-columns="drawerLeftColumns"
      :right-columns="drawerRightColumns"
      :saving="edgeDrawer.saving"
      :error="edgeDrawer.error"
      @close="closeEdgeDrawer"
      @save="saveEdgeDrawer"
      @delete="deleteEdgeFromDrawer"
    />
    <!-- 业务域弹窗 -->
    <div
      v-if="domainModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="domainModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ domainModal.mode === 'create' ? '新增业务域' : '编辑业务域' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="domainModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">业务域 ID *</label>
              <input
                v-model="domainModal.form.domain_id"
                :disabled="domainModal.mode === 'edit'"
                placeholder="例如 dom_limit"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">业务域名称 *</label>
              <input
                v-model="domainModal.form.domain_name"
                placeholder="例如 合规限额监控"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">核心实体</label>
              <input
                v-model="domainModal.form.entity_name"
                placeholder="例如 限额规则"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="domainModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">说明</label>
            <input
              v-model="domainModal.form.description"
              placeholder="业务域范围说明"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">领域口径 / 黑话提示（prompt_hints）</label>
            <textarea
              v-model="domainModal.form.prompt_hints"
              rows="4"
              placeholder="例如：超限指使用率>=100%，预警指使用率>=80%；限额使用率=占用敞口/限额上限*100。"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm leading-relaxed focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div v-if="domainModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{{ domainModal.error }}</div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="domainModal.open = false">取消</button>
          <button :disabled="domainModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveDomain">
            {{ domainModal.saving ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Few-Shot 弹窗 -->
    <div
      v-if="fewShotModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="fewShotModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-3xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ fewShotModal.mode === 'create' ? '新增动态 Few-Shot 样例' : '编辑动态 Few-Shot 样例' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="fewShotModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">样例 ID（留空自动生成）</label>
              <input
                v-model="fewShotModal.form.shot_id"
                :disabled="fewShotModal.mode === 'edit'"
                placeholder="例如 shot_limit_usage"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域 *</label>
              <select
                v-model="fewShotModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">示例问题 *</label>
              <input
                v-model="fewShotModal.form.question"
                placeholder="例如：查目前限额使用率大于等于80%的限额名称、上限、占用敞口和使用率"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">DSL JSON *</label>
            <CodeEditor
              v-model="fewShotModal.form.dsl_json_text"
              lang="json"
              min-height="220px"
              max-height="360px"
            />
          </div>
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">备注</label>
              <input
                v-model="fewShotModal.form.note"
                placeholder="样例说明"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="fewShotModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div v-if="fewShotModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{{ fewShotModal.error }}</div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="fewShotModal.open = false">取消</button>
          <button :disabled="fewShotModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveFewShot">
            {{ fewShotModal.saving ? '保存中…' : '保存样例' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 实体对齐配置弹窗 -->
    <div
      v-if="entityModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="entityModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ entityModal.mode === 'create' ? '新增实体对齐配置' : '编辑实体对齐配置' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="entityModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">实体索引键 *</label>
              <input
                v-model="entityModal.form.entity_index_key"
                :disabled="entityModal.mode === 'edit'"
                placeholder="例如 idx_limit_rule"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">显示名称 *</label>
              <input
                v-model="entityModal.form.display_name"
                placeholder="例如 限额规则"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
              <select
                v-model="entityModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">来源数据对象 *</label>
              <select
                v-model="entityModal.form.source_object_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                  {{ obj.obj_name }}（{{ obj.obj_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">编码列 *</label>
              <input
                v-model="entityModal.form.code_col"
                placeholder="例如 limit_id"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">名称列 *</label>
              <input
                v-model="entityModal.form.name_col"
                placeholder="例如 limit_name"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">别名列（逗号分隔，可留空）</label>
              <input
                v-model="entityModal.form.alias_cols_text"
                placeholder="例如 alias_name, short_name"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">目标编码字段池 *</label>
              <select
                v-model="entityModal.form.target_code_pool_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option v-for="pool in pools" :key="pool.pool_id" :value="pool.pool_id">
                  {{ pool.pool_name }}（{{ pool.pool_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="entityModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
          </div>
          <div v-if="entityModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">{{ entityModal.error }}</div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="entityModal.open = false">取消</button>
          <button :disabled="entityModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveEntityConfig">
            {{ entityModal.saving ? '保存中…' : '保存配置' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 数据源配置弹窗 -->
    <div
      v-if="datasourceModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="datasourceModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ datasourceModal.mode === 'create' ? '新增数据源' : '编辑数据源' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="datasourceModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据源 ID *</label>
              <input
                v-model="datasourceModal.form.ds_id"
                :disabled="datasourceModal.mode === 'edit'"
                placeholder="例如 ds_default_pg"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据源名称 *</label>
              <input
                v-model="datasourceModal.form.ds_name"
                placeholder="例如 风控默认 PostgreSQL"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据库方言</label>
              <select
                v-model="datasourceModal.form.dialect"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
                @change="onDatasourceDialectChange"
              >
                <option value="postgres">PostgreSQL</option>
                <option value="mysql">MySQL</option>
                <option value="clickhouse">ClickHouse</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="datasourceModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">主机地址 *</label>
              <input
                v-model="datasourceModal.form.host"
                placeholder="例如 mysql-risk 或 127.0.0.1"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">端口 *</label>
              <input
                v-model.number="datasourceModal.form.port"
                type="number"
                min="1"
                max="65535"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据库名 *</label>
              <input
                v-model="datasourceModal.form.database_name"
                placeholder="例如 risk_db"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">用户名 *</label>
              <input
                v-model="datasourceModal.form.username"
                placeholder="只读账号"
                autocomplete="off"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                密码{{ datasourceModal.mode === 'create' ? ' *' : '（留空保持不变）' }}
              </label>
              <input
                v-model="datasourceModal.form.password"
                type="password"
                autocomplete="new-password"
                :placeholder="
                  datasourceModal.mode === 'edit'
                    ? '已加密存储，不回显；留空则保持原密码不变'
                    : '输入数据库密码，保存时使用 Fernet 加密落库'
                "
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
              <div class="mt-1 text-[11px] text-slate-500">
                编辑时不会回放或回显已有密码，仅在填写新密码时覆盖更新。
              </div>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">扩展参数（JSON 对象，可留空）</label>
              <textarea
                v-model="datasourceModal.form.extra_params_text"
                rows="3"
                placeholder='例如：{"connect_timeout": 5}'
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              ></textarea>
            </div>
          </div>
          <div
            v-if="datasourceModal.form.dialect === 'clickhouse'"
            class="flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-800"
          >
            <span class="mt-0.5 inline-flex rounded bg-amber-200/70 px-1 font-mono text-[10px] font-semibold text-amber-900">
              {{ datasourceModal.form.port || 8123 }}
            </span>
            <span>使用 ClickHouse HTTP 接口端口（默认 8123），请配置只读账号。</span>
          </div>
          <div class="flex items-center gap-2">
            <input
              id="ds-default"
              v-model="datasourceModal.form.is_default"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <label for="ds-default" class="text-sm text-slate-700">设为默认数据源</label>
          </div>
          <div v-if="datasourceModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ datasourceModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="datasourceModal.open = false">取消</button>
          <button :disabled="datasourceModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveDatasource">
            {{ datasourceModal.saving ? '保存中…' : '保存数据源' }}
          </button>
        </div>
      </div>
    </div>

    <!-- Phase 5B：5 步向导式新建业务专题 -->
    <DomainWizardModal
      :open="wizardOpen"
      :domains="domains"
      :datasources="datasources"
      :pools="pools"
      :objects="objects"
      :edges="edges"
      :mappings="mappings"
      :object-columns="objectColumns"
      :rls-rules="rlsRules"
      @close="wizardOpen = false"
      @reload="loadAll"
      @finished="loadAll"
    />

    <!-- Phase 5B：保存/删除前爆炸半径预警确认卡 -->
    <ImpactConfirmModal
      :open="impactConfirm.open"
      :title="impactConfirm.title"
      :action-label="impactConfirm.actionLabel"
      :target-name="impactConfirm.targetName"
      :result="impactConfirm.result"
      @cancel="cancelImpactAction"
      @confirm="confirmImpactAction"
    />

    <!-- Phase 6A：SELECT * 自动带字段注释展开确认弹窗 -->
    <SqlExpandConfirmModal
      :open="sqlExpandModal.open"
      :expanded-sql="sqlExpandModal.expanded_sql"
      :columns="sqlExpandModal.columns"
      :loading="sqlExpandModal.loading"
      @cancel="cancelSqlExpansion"
      @confirm="confirmSqlExpansion"
    />

    <!-- Phase 6A：语义字段一站式配置台 -->
    <SemanticFieldStudio
      :open="semanticStudio.open"
      :object-id="semanticStudio.object_id"
      :object-name="semanticStudio.object_name"
      @close="semanticStudio.open = false"
      @changed="loadAll"
    />
  </section>
</template>
