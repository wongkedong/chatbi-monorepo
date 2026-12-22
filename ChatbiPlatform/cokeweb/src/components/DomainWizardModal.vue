<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { api } from '@/api/client'
import CodeEditor from '@/components/CodeEditor.vue'
import ObjectRelationCanvas from '@/components/ObjectRelationCanvas.vue'
import RelationEdgeDrawer from '@/components/RelationEdgeDrawer.vue'
import { AGG_RULE_OPTIONS, buildPoolRows, rowsToBatchItems } from '@/utils/poolBatch'
import type { BatchPoolRow } from '@/utils/poolBatch'
import type {
  AskResponse,
  BatchCreatePoolsResponse,
  DataObjectCreate,
  DataObjectOut,
  DataObjectUpdate,
  DatasourceOut,
  DatasourceTestResponse,
  DomainCreate,
  DomainOut,
  DryRunResponse,
  EdgeCreate,
  EdgeOut,
  EdgeUpdate,
  FieldPoolOut,
  MappingOut,
  RlsRuleOut,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = withDefaults(
  defineProps<{
    open: boolean
    domains?: DomainOut[]
    datasources?: DatasourceOut[]
    pools?: FieldPoolOut[]
    objects?: DataObjectOut[]
    edges?: EdgeOut[]
    mappings?: MappingOut[]
    objectColumns?: Record<string, string[]>
    rlsRules?: RlsRuleOut[]
  }>(),
  {
    domains: () => [],
    datasources: () => [],
    pools: () => [],
    objects: () => [],
    edges: () => [],
    mappings: () => [],
    objectColumns: () => ({}),
    rlsRules: () => [],
  },
)

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'reload'): void
  (event: 'finished'): void
}>()

const STEPS = [
  { index: 1, title: '数据源与业务域' },
  { index: 2, title: '编写对象 SQL' },
  { index: 3, title: '一键批量建池' },
  { index: 4, title: '配置对象关系' },
  { index: 5, title: '迷你试问验收' },
]

const currentStep = ref(1)

const wizard = reactive({
  datasourceId: '',
  domainMode: 'existing' as 'existing' | 'create',
  domainId: '',
  newDomain: {
    domain_id: '',
    domain_name: '',
    entity_name: '',
    description: '',
  },
  testing: false,
  testResult: null as DatasourceTestResponse | null,
  creatingDomain: false,
  objectForm: {
    obj_id: '',
    obj_name: '',
    table_name: '',
    sql_template: '',
    grain: 'PRODUCT',
    layer_weight: 10,
    latest_biz_date: '',
    obj_desc: '',
  },
  dryRunLoading: false,
  dryRunResult: null as DryRunResponse | null,
  poolRows: [] as BatchPoolRow[],
  savingObject: false,
  objectSaved: false,
  batchLoading: false,
  batchResult: null as BatchCreatePoolsResponse | null,
  rlsPolicyKey: '',
  maskingPoolId: '',
  maskingRule: 'NONE',
  savingOptional: false,
  question: '',
  asking: false,
  askResult: null as AskResponse | null,
  askError: '',
  error: '',
})

const activeDomainId = computed(() => {
  if (wizard.domainMode === 'create') return wizard.newDomain.domain_id.trim() || wizard.domainId
  return wizard.domainId
})

const selectedDatasource = computed(
  () => props.datasources.find((ds) => ds.ds_id === wizard.datasourceId) || null,
)

const wizardObjectPools = computed(() => {
  const objId = wizard.objectForm.obj_id.trim()
  if (!objId) return props.pools
  const mappedPoolIds = new Set(
    props.mappings.filter((m) => m.obj_id === objId).map((m) => m.pool_id),
  )
  const mapped = props.pools.filter((pool) => mappedPoolIds.has(pool.pool_id))
  return mapped.length ? mapped : props.pools
})

function resetWizard(): void {
  currentStep.value = 1
  wizard.error = ''
  wizard.datasourceId =
    props.datasources.find((ds) => ds.is_default)?.ds_id ||
    props.datasources[0]?.ds_id ||
    'ds_default_pg'
  wizard.domainMode = 'existing'
  wizard.domainId = props.domains[0]?.domain_id || 'dom_product'
  wizard.newDomain = { domain_id: '', domain_name: '', entity_name: '', description: '' }
  wizard.testing = false
  wizard.testResult = null
  wizard.creatingDomain = false
  wizard.objectForm = {
    obj_id: '',
    obj_name: '',
    table_name: '',
    sql_template: '',
    grain: 'PRODUCT',
    layer_weight: 10,
    latest_biz_date: '',
    obj_desc: '',
  }
  wizard.dryRunLoading = false
  wizard.dryRunResult = null
  wizard.poolRows = []
  wizard.savingObject = false
  wizard.objectSaved = false
  wizard.batchLoading = false
  wizard.batchResult = null
  wizard.rlsPolicyKey = ''
  wizard.maskingPoolId = ''
  wizard.maskingRule = 'NONE'
  wizard.savingOptional = false
  wizard.question = ''
  wizard.asking = false
  wizard.askResult = null
  wizard.askError = ''
  edgeDrawer.open = false
}

watch(
  () => props.open,
  (open) => {
    if (open) resetWizard()
  },
  { immediate: true },
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function testDatasourceConnection(): Promise<void> {
  if (wizard.testing || !wizard.datasourceId) return
  wizard.testing = true
  wizard.error = ''
  wizard.testResult = null
  try {
    wizard.testResult = await api.testDatasource(wizard.datasourceId)
  } catch (error) {
    wizard.testResult = {
      success: false,
      ok: false,
      message: errorMessage(error),
      error: errorMessage(error),
    }
  } finally {
    wizard.testing = false
  }
}

async function createNewDomain(): Promise<boolean> {
  if (wizard.creatingDomain) return false
  const form = wizard.newDomain
  const domainId = form.domain_id.trim()
  const domainName = form.domain_name.trim()
  if (!domainId) {
    wizard.error = '请输入新业务域 ID'
    return false
  }
  if (!domainName) {
    wizard.error = '请输入新业务域名称'
    return false
  }
  wizard.creatingDomain = true
  wizard.error = ''
  try {
    const payload: DomainCreate = {
      domain_id: domainId,
      domain_name: domainName,
      entity_name: form.entity_name.trim(),
      description: form.description.trim(),
      prompt_hints: '',
      status: 'ACTIVE',
    }
    await api.createDomain(payload)
    wizard.domainId = domainId
    wizard.domainMode = 'existing'
    showToast(`业务域「${domainName}」已创建`)
    emit('reload')
    return true
  } catch (error) {
    wizard.error = `创建业务域失败：${errorMessage(error)}`
    return false
  } finally {
    wizard.creatingDomain = false
  }
}

async function performDryRun(): Promise<boolean> {
  const sqlText = wizard.objectForm.sql_template.trim()
  if (!sqlText) {
    wizard.error = '请输入 SQL 模板'
    return false
  }
  if (!wizard.datasourceId) {
    wizard.error = '请先选择数据源'
    return false
  }
  wizard.dryRunLoading = true
  wizard.error = ''
  try {
    const result = await api.dryRunObject(sqlText, wizard.datasourceId)
    wizard.dryRunResult = result
    if (result.valid) {
      const columns = Array.isArray(result.columns) ? result.columns : []
      const previous = new Map(wizard.poolRows.map((row) => [row.physical_col, row]))
      const fresh = buildPoolRows(columns, props.pools)
      wizard.poolRows = fresh.map((row) => previous.get(row.physical_col) || row)
      return true
    }
    return false
  } catch (error) {
    wizard.error = `Dry-Run 失败：${errorMessage(error)}`
    return false
  } finally {
    wizard.dryRunLoading = false
  }
}

async function validateStepOne(): Promise<boolean> {
  if (!wizard.datasourceId) {
    wizard.error = '请选择数据源'
    return false
  }
  if (wizard.domainMode === 'create') {
    const ok = await createNewDomain()
    if (!ok) return false
    wizard.domainMode = 'existing'
    wizard.domainId = wizard.newDomain.domain_id.trim()
  }
  if (!wizard.domainId) {
    wizard.error = '请选择或新建业务域'
    return false
  }
  return true
}

async function saveObjectAndNext(): Promise<void> {
  if (wizard.savingObject) return
  wizard.error = ''
  const objId = wizard.objectForm.obj_id.trim()
  const objName = wizard.objectForm.obj_name.trim()
  const sqlText = wizard.objectForm.sql_template.trim()
  if (!objId) {
    wizard.error = '请输入对象 ID'
    return
  }
  if (!objName) {
    wizard.error = '请输入对象名称'
    return
  }
  if (!sqlText) {
    wizard.error = '请输入 SQL 模板'
    return
  }
  const layerWeight = Number(wizard.objectForm.layer_weight)
  if (!Number.isFinite(layerWeight) || layerWeight < 1) {
    wizard.error = '层级权重必须为正整数'
    return
  }
  wizard.savingObject = true
  try {
    const dryRunFresh =
      wizard.dryRunResult?.valid &&
      String(wizard.dryRunResult.sql_template || '').trim() === sqlText
    if (!dryRunFresh) {
      const ok = await performDryRun()
      if (!ok) {
        if (!wizard.error) wizard.error = '请先通过 Dry-Run 语法测试并抽取物理列'
        return
      }
    }
    const latestBizDate = wizard.objectForm.latest_biz_date.trim() || null
    if (!wizard.objectSaved) {
      const payload: DataObjectCreate = {
        obj_id: objId,
        obj_name: objName,
        obj_desc: wizard.objectForm.obj_desc.trim(),
        table_name: wizard.objectForm.table_name.trim(),
        sql_template: sqlText,
        grain: wizard.objectForm.grain.trim() || 'UNKNOWN',
        layer_weight: layerWeight,
        latest_biz_date: latestBizDate,
        rls_policy_key: wizard.rlsPolicyKey || null,
        status: 'ACTIVE',
        domain_id: activeDomainId.value || 'dom_product',
        datasource_id: wizard.datasourceId,
      }
      await api.createObject(payload)
      wizard.objectSaved = true
      showToast('数据对象已创建，已进入语义字段批量建池')
    } else {
      const payload: DataObjectUpdate = {
        obj_name: objName,
        obj_desc: wizard.objectForm.obj_desc.trim(),
        table_name: wizard.objectForm.table_name.trim(),
        sql_template: sqlText,
        grain: wizard.objectForm.grain.trim() || 'UNKNOWN',
        layer_weight: layerWeight,
        latest_biz_date: latestBizDate,
        domain_id: activeDomainId.value || 'dom_product',
        datasource_id: wizard.datasourceId,
      }
      await api.updateObject(objId, payload)
      showToast('数据对象已更新')
    }
    const previous = new Map(wizard.poolRows.map((row) => [row.physical_col, row]))
    const fresh = buildPoolRows(
      Array.isArray(wizard.dryRunResult?.columns) ? wizard.dryRunResult.columns : [],
      props.pools,
    )
    wizard.poolRows = fresh.map((row) => previous.get(row.physical_col) || row)
    wizard.batchResult = null
    emit('reload')
    currentStep.value = 3
  } catch (error) {
    wizard.error = errorMessage(error)
  } finally {
    wizard.savingObject = false
  }
}

async function runBatchCreate(): Promise<void> {
  if (wizard.batchLoading) return
  wizard.error = ''
  const objId = wizard.objectForm.obj_id.trim()
  if (!wizard.objectSaved) {
    wizard.error = '请先完成上一步保存数据对象'
    return
  }
  const items = rowsToBatchItems(wizard.poolRows)
  if (!items.length) {
    wizard.error = '请至少勾选一个物理列'
    return
  }
  wizard.batchLoading = true
  try {
    const result = await api.batchCreatePools({
      object_id: objId,
      domain_id: activeDomainId.value || 'dom_product',
      items,
    })
    wizard.batchResult = result
    showToast(
      `批量建池完成：新建 ${result.created_pools} 个语义字段、${result.created_mappings} 条映射` +
        (result.skipped?.length ? `，跳过 ${result.skipped.length} 项` : ''),
    )
    emit('reload')
  } catch (error) {
    wizard.error = `批量建池失败：${errorMessage(error)}`
  } finally {
    wizard.batchLoading = false
  }
}

function selectAllPoolRows(selected: boolean): void {
  for (const row of wizard.poolRows) row.selected = selected
}

async function applyRlsBinding(): Promise<void> {
  if (wizard.savingOptional) return
  const objId = wizard.objectForm.obj_id.trim()
  if (!objId || !wizard.objectSaved) return
  wizard.savingOptional = true
  wizard.error = ''
  try {
    await api.updateObject(objId, { rls_policy_key: wizard.rlsPolicyKey || null })
    showToast(wizard.rlsPolicyKey ? '已绑定 RLS 策略' : '已解除 RLS 策略绑定')
    emit('reload')
  } catch (error) {
    wizard.error = `绑定 RLS 失败：${errorMessage(error)}`
  } finally {
    wizard.savingOptional = false
  }
}

async function applyMaskingRule(): Promise<void> {
  if (wizard.savingOptional) return
  if (!wizard.maskingPoolId) {
    wizard.error = '请选择需要配置脱敏规则的语义字段'
    return
  }
  wizard.savingOptional = true
  wizard.error = ''
  try {
    await api.updatePool(wizard.maskingPoolId, { masking_rule: wizard.maskingRule })
    showToast('语义字段脱敏规则已更新')
    emit('reload')
  } catch (error) {
    wizard.error = `配置脱敏失败：${errorMessage(error)}`
  } finally {
    wizard.savingOptional = false
  }
}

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
  () => props.objects.find((obj) => obj.obj_id === edgeDrawer.left_obj_id) || null,
)
const drawerRightObject = computed(
  () => props.objects.find((obj) => obj.obj_id === edgeDrawer.right_obj_id) || null,
)
const drawerLeftColumns = computed(() => props.objectColumns[edgeDrawer.left_obj_id] || [])
const drawerRightColumns = computed(() => props.objectColumns[edgeDrawer.right_obj_id] || [])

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

async function saveWizardEdge(payload: EdgeCreate | EdgeUpdate): Promise<void> {
  if (edgeDrawer.saving) return
  edgeDrawer.saving = true
  edgeDrawer.error = ''
  try {
    if (edgeDrawer.mode === 'create') {
      await api.createEdge(payload as EdgeCreate)
      showToast('物理对象关系已创建')
    } else if (edgeDrawer.edge) {
      await api.updateEdge(edgeDrawer.edge.edge_id, payload as EdgeUpdate)
      showToast('物理对象关系已更新')
    }
    edgeDrawer.open = false
    emit('reload')
  } catch (error) {
    edgeDrawer.error = errorMessage(error)
  } finally {
    edgeDrawer.saving = false
  }
}

async function deleteWizardEdge(edge: EdgeOut): Promise<void> {
  if (edgeDrawer.saving) return
  edgeDrawer.saving = true
  edgeDrawer.error = ''
  try {
    await api.deleteEdge(edge.edge_id)
    showToast('物理对象关系已删除')
    edgeDrawer.open = false
    emit('reload')
  } catch (error) {
    edgeDrawer.error = errorMessage(error)
  } finally {
    edgeDrawer.saving = false
  }
}

async function runTestQuestion(): Promise<void> {
  if (wizard.asking) return
  wizard.askError = ''
  wizard.error = ''
  const question = wizard.question.trim()
  if (!question) {
    wizard.askError = '请输入一条验收问句'
    return
  }
  wizard.asking = true
  wizard.askResult = null
  try {
    wizard.askResult = await api.askQuestion({ question })
  } catch (error) {
    wizard.askError = `试问失败：${errorMessage(error)}`
  } finally {
    wizard.asking = false
  }
}

const askColumns = computed<string[]>(() => {
  const result = wizard.askResult
  if (!result) return []
  if (Array.isArray(result.columns) && result.columns.length) return result.columns
  const rows = Array.isArray(result.rows) ? result.rows : []
  if (rows.length && rows[0] && typeof rows[0] === 'object') {
    return Object.keys(rows[0])
  }
  return []
})

const askRows = computed<Record<string, unknown>[]>(() => {
  const rows = wizard.askResult?.rows
  return Array.isArray(rows) ? rows.slice(0, 8) : []
})

async function nextStep(): Promise<void> {
  wizard.error = ''
  if (currentStep.value === 1) {
    if (await validateStepOne()) currentStep.value = 2
    return
  }
  if (currentStep.value === 2) {
    await saveObjectAndNext()
    return
  }
  if (currentStep.value === 3) {
    if (!wizard.batchResult) {
      wizard.error = '请先点击「一键批量生成语义字段与映射」完成建池'
      return
    }
    currentStep.value = 4
    return
  }
  if (currentStep.value === 4) {
    currentStep.value = 5
  }
}

function prevStep(): void {
  wizard.error = ''
  if (currentStep.value > 1) currentStep.value -= 1
}

function handlePrevStep(): void {
  if (currentStep.value === 1) {
    emit('close')
    return
  }
  prevStep()
}

function finishWizard(): void {
  showToast('向导式新建业务专题完成')
  emit('finished')
  emit('close')
}
</script>

<template>
  <div
    v-if="props.open"
    class="fixed inset-0 z-[65] flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
    @click.self="emit('close')"
  >
    <div class="fade-in flex max-h-[92vh] w-full max-w-5xl flex-col overflow-hidden rounded-2xl bg-white shadow-2xl">
      <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
        <div>
          <h3 class="text-base font-semibold text-slate-900">向导式新建业务专题</h3>
          <p class="mt-1 text-xs text-slate-500">
            5 步引导完成数据源与业务域、数据对象 SQL、物理列批量建池、对象关系与迷你试问验收。
          </p>
        </div>
        <button
          type="button"
          class="text-xl leading-none text-slate-400 hover:text-slate-600"
          @click="emit('close')"
        >
          &times;
        </button>
      </div>

      <!-- 步骤条 -->
      <div class="flex flex-wrap items-center gap-1.5 border-b border-slate-100 bg-slate-50/60 px-5 py-3">
        <div
          v-for="step in STEPS"
          :key="step.index"
          class="flex items-center gap-1.5"
        >
          <div
            class="inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] font-medium"
            :class="
              currentStep === step.index
                ? 'border-blue-300 bg-blue-50 text-blue-700'
                : currentStep > step.index
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                  : 'border-slate-200 bg-white text-slate-400'
            "
          >
            <span
              class="inline-flex h-4 w-4 items-center justify-center rounded-full text-[10px] font-bold"
              :class="
                currentStep === step.index
                  ? 'bg-blue-600 text-white'
                  : currentStep > step.index
                    ? 'bg-emerald-500 text-white'
                    : 'bg-slate-200 text-slate-500'
              "
            >
              {{ currentStep > step.index ? '✓' : step.index }}
            </span>
            {{ step.title }}
          </div>
          <span v-if="step.index < STEPS.length" class="text-slate-300">—</span>
        </div>
      </div>

      <div class="custom-scrollbar min-h-0 flex-1 overflow-y-auto px-5 py-4">
        <!-- 步骤 1：数据源与业务域 -->
        <div v-if="currentStep === 1" class="space-y-4">
          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-4">
            <div class="text-xs font-semibold text-slate-700">1. 选择数据源并测试连接</div>
            <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
              <select
                v-model="wizard.datasourceId"
                class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              >
                <option value="">请选择数据源</option>
                <option v-for="ds in props.datasources" :key="ds.ds_id" :value="ds.ds_id">
                  {{ ds.ds_name }}（{{ ds.dialect }} · {{ ds.host }}:{{ ds.port }} / {{ ds.database_name }}）
                </option>
              </select>
              <button
                type="button"
                :disabled="wizard.testing || !wizard.datasourceId"
                class="rounded-lg border border-blue-200 bg-blue-50 px-3.5 py-2 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                @click="testDatasourceConnection"
              >
                {{ wizard.testing ? '测试中…' : '测试数据源连接' }}
              </button>
            </div>
            <div
              v-if="wizard.testResult"
              class="mt-2 rounded-lg border px-3 py-2 text-xs"
              :class="
                wizard.testResult.success
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                  : 'border-rose-200 bg-rose-50 text-rose-700'
              "
            >
              {{ wizard.testResult.success ? '连接成功' : '连接失败' }}：
              {{ wizard.testResult.message || wizard.testResult.error || '-' }}
              <span v-if="selectedDatasource" class="ml-1 text-slate-500">
                （{{ selectedDatasource.dialect }}）
              </span>
            </div>
          </div>

          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-4">
            <div class="text-xs font-semibold text-slate-700">2. 选择已有业务域或新建业务域</div>
            <div class="mt-3 flex gap-2">
              <button
                type="button"
                class="rounded-lg border px-3 py-1.5 text-xs font-medium transition"
                :class="
                  wizard.domainMode === 'existing'
                    ? 'border-blue-300 bg-blue-50 text-blue-700'
                    : 'border-slate-200 bg-white text-slate-500'
                "
                @click="wizard.domainMode = 'existing'"
              >
                选择已有业务域
              </button>
              <button
                type="button"
                class="rounded-lg border px-3 py-1.5 text-xs font-medium transition"
                :class="
                  wizard.domainMode === 'create'
                    ? 'border-blue-300 bg-blue-50 text-blue-700'
                    : 'border-slate-200 bg-white text-slate-500'
                "
                @click="wizard.domainMode = 'create'"
              >
                新建业务域
              </button>
            </div>

            <div v-if="wizard.domainMode === 'existing'" class="mt-3">
              <label class="mb-1 block text-xs font-medium text-slate-600">业务域 *</label>
              <select
                v-model="wizard.domainId"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              >
                <option value="">请选择业务域</option>
                <option v-for="domain in props.domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
            <div v-else class="mt-3 space-y-3">
              <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label class="mb-1 block text-xs font-medium text-slate-600">业务域 ID *</label>
                  <input
                    v-model="wizard.newDomain.domain_id"
                    placeholder="例如 dom_credit"
                    class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-slate-600">业务域名称 *</label>
                  <input
                    v-model="wizard.newDomain.domain_name"
                    placeholder="例如 信用风险专题"
                    class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-slate-600">核心实体</label>
                  <input
                    v-model="wizard.newDomain.entity_name"
                    placeholder="例如 发行人"
                    class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                </div>
                <div>
                  <label class="mb-1 block text-xs font-medium text-slate-600">业务说明</label>
                  <input
                    v-model="wizard.newDomain.description"
                    placeholder="描述专题分析范围"
                    class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                  />
                </div>
              </div>
              <button
                type="button"
                :disabled="wizard.creatingDomain"
                class="rounded-lg border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                @click="createNewDomain"
              >
                {{ wizard.creatingDomain ? '创建中…' : '立即创建业务域' }}
              </button>
            </div>
          </div>
        </div>

        <!-- 步骤 2：数据对象 SQL 与 Dry-Run 抽列 -->
        <div v-else-if="currentStep === 2" class="space-y-3">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">对象 ID *</label>
              <input
                v-model="wizard.objectForm.obj_id"
                :disabled="wizard.objectSaved"
                placeholder="例如 obj_credit_exposure"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">对象名称 *</label>
              <input
                v-model="wizard.objectForm.obj_name"
                placeholder="例如 信用敞口日度表"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">物理表名</label>
              <input
                v-model="wizard.objectForm.table_name"
                placeholder="例如 dws_credit_exposure_daily"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">粒度</label>
              <input
                v-model="wizard.objectForm.grain"
                placeholder="PRODUCT / PRODUCT_DATE / CUSTOM"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">层级权重</label>
              <input
                v-model.number="wizard.objectForm.layer_weight"
                type="number"
                min="1"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">最新就绪日（可留空）</label>
              <input
                v-model="wizard.objectForm.latest_biz_date"
                placeholder="例如 2026-12-18"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">对象描述</label>
            <input
              v-model="wizard.objectForm.obj_desc"
              placeholder="对象业务含义说明"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
            />
          </div>
          <div>
            <div class="mb-1.5 flex items-center justify-between">
              <label class="text-xs font-medium text-slate-600">SQL 模板（CodeMirror 6）*</label>
              <button
                type="button"
                :disabled="wizard.dryRunLoading || !wizard.objectForm.sql_template.trim()"
                class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                @click="performDryRun"
              >
                {{ wizard.dryRunLoading ? 'Dry-Run 抽列中…' : 'Dry-Run 抽取物理列' }}
              </button>
            </div>
            <div class="grid grid-cols-1 gap-3 lg:grid-cols-[minmax(0,1fr)_260px]">
              <CodeEditor
                v-model="wizard.objectForm.sql_template"
                lang="sql"
                placeholder="SELECT * FROM dws_prod_val_daily"
                min-height="220px"
                max-height="340px"
              />
              <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3">
                <div class="text-xs font-semibold text-slate-700">Dry-Run 抽取物理列</div>
                <div v-if="wizard.dryRunResult" class="mt-2 text-xs">
                  <template v-if="wizard.dryRunResult.valid">
                    <div class="mb-2 text-emerald-700">
                      通过，共 {{ wizard.dryRunResult.columns?.length || 0 }} 列
                    </div>
                    <div class="custom-scrollbar max-h-56 space-y-1 overflow-y-auto">
                      <div
                        v-for="row in wizard.poolRows"
                        :key="row.physical_col"
                        class="flex items-center justify-between gap-2 rounded-md border border-slate-200 bg-white px-2 py-1"
                      >
                        <span class="truncate font-mono text-[11px] text-slate-700">
                          {{ row.physical_col }}
                        </span>
                        <span class="shrink-0 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-500">
                          {{ row.data_type }}
                        </span>
                      </div>
                    </div>
                  </template>
                  <div v-else class="text-rose-700">
                    校验失败：{{ wizard.dryRunResult.error }}
                  </div>
                </div>
                <div v-else class="mt-2 text-[11px] leading-relaxed text-slate-400">
                  点击右上方「Dry-Run 抽取物理列」，成功后将在下一步展示可勾选的物理列清单。
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 步骤 3：勾选物理列一键批量建池 -->
        <div v-else-if="currentStep === 3" class="space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div class="text-xs font-semibold text-slate-700">3. 勾选物理列一键批量创建语义字段与映射</div>
              <div class="mt-0.5 text-[11px] text-slate-400">
                行内可微调中文名与聚合规则，提交后单事务原子落库并自动刷新血缘与 cokeai 索引。
              </div>
            </div>
            <div class="flex items-center gap-2 text-[11px]">
              <button type="button" class="text-blue-600 hover:underline" @click="selectAllPoolRows(true)">全选</button>
              <button type="button" class="text-slate-500 hover:underline" @click="selectAllPoolRows(false)">取消全选</button>
            </div>
          </div>
          <div class="custom-scrollbar max-h-[340px] overflow-auto rounded-xl border border-slate-200">
            <table class="min-w-full text-xs">
              <thead class="sticky top-0 bg-slate-50 text-slate-600">
                <tr>
                  <th class="px-3 py-2 text-left font-medium">选择</th>
                  <th class="px-3 py-2 text-left font-medium">物理列 / 推断类型</th>
                  <th class="px-3 py-2 text-left font-medium">语义字段 ID</th>
                  <th class="px-3 py-2 text-left font-medium">中文名</th>
                  <th class="px-3 py-2 text-left font-medium">聚合规则</th>
                  <th class="px-3 py-2 text-left font-medium">主映射/时间轴</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                <tr
                  v-for="row in wizard.poolRows"
                  :key="row.physical_col"
                  class="hover:bg-slate-50/60"
                  :class="row.selected ? '' : 'opacity-50'"
                >
                  <td class="px-3 py-2">
                    <input v-model="row.selected" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
                  </td>
                  <td class="px-3 py-2">
                    <div class="font-mono text-slate-700">{{ row.physical_col }}</div>
                    <span class="mt-0.5 inline-block rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 text-[10px] text-slate-500">
                      {{ row.data_type }}
                    </span>
                  </td>
                  <td class="px-3 py-2 font-mono text-[11px] text-blue-600">{{ row.pool_id }}</td>
                  <td class="px-3 py-2">
                    <input
                      v-model="row.pool_name"
                      class="w-40 rounded-md border border-slate-300 px-2 py-1 text-xs focus:border-blue-500 focus:outline-none"
                    />
                  </td>
                  <td class="px-3 py-2">
                    <select
                      v-model="row.agg_rule"
                      class="w-52 rounded-md border border-slate-300 bg-white px-2 py-1 text-xs focus:border-blue-500 focus:outline-none"
                    >
                      <option v-for="opt in AGG_RULE_OPTIONS" :key="opt.value" :value="opt.value">
                        {{ opt.label }}
                      </option>
                    </select>
                  </td>
                  <td class="px-3 py-2">
                    <div class="flex items-center gap-2">
                      <label class="inline-flex items-center gap-1 text-[11px] text-slate-600">
                        <input v-model="row.is_primary" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
                        主映射
                      </label>
                      <label class="inline-flex items-center gap-1 text-[11px] text-slate-600">
                        <input v-model="row.is_time_axis" type="checkbox" class="h-3.5 w-3.5 rounded border-slate-300 text-blue-600" />
                        时间轴
                      </label>
                    </div>
                  </td>
                </tr>
                <tr v-if="wizard.poolRows.length === 0">
                  <td colspan="6" class="px-3 py-8 text-center text-slate-400">
                    暂无物理列，请返回上一步执行 Dry-Run 抽列
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              :disabled="wizard.batchLoading"
              class="rounded-xl bg-blue-600 px-4 py-2 text-xs font-medium text-white hover:bg-blue-700 disabled:opacity-50"
              @click="runBatchCreate"
            >
              {{ wizard.batchLoading ? '批量建池中…' : '一键批量生成语义字段与映射' }}
            </button>
            <div
              v-if="wizard.batchResult"
              class="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-[11px] text-emerald-700"
            >
              新建语义字段 {{ wizard.batchResult.created_pools }} 个 · 新建映射
              {{ wizard.batchResult.created_mappings }} 条
              <span v-if="wizard.batchResult.skipped?.length">
                · 跳过 {{ wizard.batchResult.skipped.length }} 项
              </span>
            </div>
          </div>
        </div>

        <!-- 步骤 4：配置对象间关系 + 选配 RLS/脱敏 -->
        <div v-else-if="currentStep === 4" class="space-y-4">
          <div>
            <div class="mb-2 text-xs font-semibold text-slate-700">4. 配置对象间关系（精简连线画布）</div>
            <ObjectRelationCanvas
              :objects="props.objects"
              :edges="props.edges"
              :datasources="props.datasources"
              :object-columns="props.objectColumns"
              @create-edge="openCreateEdgeDrawer"
              @edit-edge="openEditEdgeDrawer"
            />
          </div>
          <div class="grid grid-cols-1 gap-3 lg:grid-cols-2">
            <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5">
              <div class="text-xs font-semibold text-slate-700">选配：绑定 RLS 行级权限策略</div>
              <div class="mt-2 flex flex-wrap items-center gap-2">
                <select
                  v-model="wizard.rlsPolicyKey"
                  class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
                >
                  <option value="">不绑定</option>
                  <option v-for="rule in props.rlsRules" :key="rule.policy_key" :value="rule.policy_key">
                    {{ rule.policy_name || rule.policy_key }}（{{ rule.policy_key }}）
                  </option>
                </select>
                <button
                  type="button"
                  :disabled="wizard.savingOptional || !wizard.objectSaved"
                  class="rounded-lg border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                  @click="applyRlsBinding"
                >
                  应用绑定
                </button>
              </div>
              <div class="mt-1.5 text-[11px] text-slate-400">
                将 RLS 策略绑定到新建数据对象 {{ wizard.objectForm.obj_id || '-' }}。
              </div>
            </div>
            <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5">
              <div class="text-xs font-semibold text-slate-700">选配：语义字段脱敏规则</div>
              <div class="mt-2 space-y-2">
                <select
                  v-model="wizard.maskingPoolId"
                  class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
                >
                  <option value="">选择语义字段</option>
                  <option v-for="pool in wizardObjectPools" :key="pool.pool_id" :value="pool.pool_id">
                    {{ pool.pool_name }}（{{ pool.pool_id }}）
                  </option>
                </select>
                <div class="flex items-center gap-2">
                  <select
                    v-model="wizard.maskingRule"
                    class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs focus:border-blue-500 focus:outline-none"
                  >
                    <option value="NONE">不脱敏（NONE）</option>
                    <option value="PHONE">手机号（PHONE）</option>
                    <option value="ID_CARD">身份证（ID_CARD）</option>
                    <option value="NAME">姓名（NAME）</option>
                    <option value="EMAIL">邮箱（EMAIL）</option>
                    <option value="HASH">哈希（HASH）</option>
                  </select>
                  <button
                    type="button"
                    :disabled="wizard.savingOptional"
                    class="rounded-lg border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100 disabled:opacity-50"
                    @click="applyMaskingRule"
                  >
                    应用脱敏
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <!-- 步骤 5：迷你试问盒 -->
        <div v-else-if="currentStep === 5" class="space-y-4">
          <div>
            <div class="text-xs font-semibold text-slate-700">5. 嵌入式迷你试问盒 · 立即发一条问句验收出数结果</div>
            <div class="mt-1 text-[11px] text-slate-400">
              基于刚完成配置的元数据直接发起问数，验证路由、字段召回、SQL 编译与真实出数链路。
            </div>
            <div class="mt-3 flex flex-wrap items-center gap-2">
              <input
                v-model="wizard.question"
                placeholder="例如：查一下最新交易日各产品的产品代码和持仓份额"
                class="min-w-0 flex-1 rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                @keydown.enter.prevent="runTestQuestion"
              />
              <button
                type="button"
                :disabled="wizard.asking"
                class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
                @click="runTestQuestion"
              >
                {{ wizard.asking ? '试问中…' : '试问验收' }}
              </button>
            </div>
          </div>
          <div
            v-if="wizard.askError"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ wizard.askError }}
          </div>
          <div v-if="wizard.askResult" class="space-y-3">
            <div
              class="rounded-xl border px-3.5 py-3 text-xs"
              :class="
                wizard.askResult.status === 'SUCCESS'
                  ? 'border-emerald-200 bg-emerald-50/70 text-emerald-800'
                  : 'border-amber-200 bg-amber-50/70 text-amber-800'
              "
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="font-semibold">问句状态：{{ wizard.askResult.status }}</div>
                <div class="text-[11px] text-slate-500">
                  返回 {{ wizard.askResult.row_count || 0 }} 行 · 耗时 {{ wizard.askResult.duration_ms || 0 }} ms
                </div>
              </div>
              <p class="mt-1.5 leading-relaxed">{{ wizard.askResult.summary || wizard.askResult.clarification_msg || '-' }}</p>
              <p v-if="wizard.askResult.error" class="mt-1 text-rose-700">{{ wizard.askResult.error }}</p>
            </div>
            <div v-if="askColumns.length" class="custom-scrollbar max-h-64 overflow-auto rounded-xl border border-slate-200">
              <table class="min-w-full text-xs">
                <thead class="sticky top-0 bg-slate-50 text-slate-600">
                  <tr>
                    <th v-for="col in askColumns" :key="col" class="whitespace-nowrap px-3 py-2 text-left font-medium">
                      {{ col }}
                    </th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-100">
                  <tr v-for="(row, idx) in askRows" :key="idx" class="hover:bg-slate-50/60">
                    <td v-for="col in askColumns" :key="`${idx}-${col}`" class="whitespace-nowrap px-3 py-1.5 text-slate-700">
                      {{ row[col] ?? '-' }}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div
              v-if="wizard.askResult.compiled_sql"
              class="rounded-xl border border-slate-200 bg-slate-50/70 p-3"
            >
              <div class="mb-1 text-[11px] font-semibold text-slate-500">确定性编译 SQL</div>
              <pre class="custom-scrollbar max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed text-slate-700">{{ wizard.askResult.compiled_sql }}</pre>
            </div>
          </div>
        </div>

        <div
          v-if="wizard.error"
          class="mt-3 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
        >
          {{ wizard.error }}
        </div>
      </div>

      <div class="flex items-center justify-between gap-2 border-t border-slate-100 px-5 py-3.5">
        <button
          type="button"
          class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
          @click="handlePrevStep"
        >
          {{ currentStep === 1 ? '关闭' : '上一步' }}
        </button>
        <div class="flex items-center gap-2">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="emit('close')"
          >
            取消
          </button>
          <button
            v-if="currentStep < 5"
            type="button"
            :disabled="wizard.savingObject || wizard.batchLoading || wizard.creatingDomain"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="nextStep"
          >
            {{
              currentStep === 1
                ? '下一步'
                : currentStep === 2
                  ? wizard.savingObject
                    ? '保存对象中…'
                    : '保存对象并下一步'
                  : '下一步'
            }}
          </button>
          <button
            v-else
            type="button"
            class="rounded-xl bg-emerald-600 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-700"
            @click="finishWizard"
          >
            完成新建专题
          </button>
        </div>
      </div>
    </div>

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
      @close="edgeDrawer.open = false"
      @save="saveWizardEdge"
      @delete="deleteWizardEdge"
    />
  </div>
</template>
