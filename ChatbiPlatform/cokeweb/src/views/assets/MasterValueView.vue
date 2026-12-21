<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Plus, RefreshCw, Tags, X } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  EntityRecord,
  FieldPoolOut,
  MasterAliasRecord,
  MasterValueSourceRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const sources = ref<MasterValueSourceRecord[]>([])
const aliases = ref<MasterAliasRecord[]>([])
const entities = ref<EntityRecord[]>([])
const objects = ref<DataObjectOut[]>([])
const pools = ref<FieldPoolOut[]>([])
const loading = ref(false)
const syncingSourceId = ref('')
const syncingAll = ref(false)
const aliasEntityFilter = ref('ent_org')

const ALIAS_ENTITY_FALLBACK = 'ent_org'

const filteredAliases = computed(() =>
  aliases.value.filter((item) => item.entity_id === aliasEntityFilter.value),
)

const entityMap = computed(() => {
  const map = new Map<string, string>()
  for (const entity of entities.value) map.set(entity.entity_id, entity.entity_name)
  return map
})

const objectMap = computed(() => {
  const map = new Map<string, DataObjectOut>()
  for (const obj of objects.value) map.set(obj.obj_id, obj)
  return map
})

const poolMap = computed(() => {
  const map = new Map<string, string>()
  for (const pool of pools.value) map.set(pool.pool_id, pool.pool_name)
  return map
})

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function entityName(entityId: string): string {
  return entityMap.value.get(entityId) || entityId
}

function objectName(objectId: string): string {
  return objectMap.value.get(objectId)?.obj_name || objectId
}

function poolLabel(poolId: string): string {
  const name = poolMap.value.get(poolId)
  return name ? `${name}（${poolId}）` : poolId
}

function formatTime(value?: string | null): string {
  if (!value) return '尚未同步'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [sourceData, aliasData, entityData, objectData, poolData] = await Promise.all([
      api.listMasterSources(),
      api.listMasterAliases(),
      api.listAssetEntities(),
      api.listObjects(),
      api.listPools(),
    ])
    sources.value = sourceData
    aliases.value = aliasData
    entities.value = entityData
    objects.value = objectData
    pools.value = poolData
    if (!entityData.some((item) => item.entity_id === aliasEntityFilter.value)) {
      aliasEntityFilter.value =
        entityData.find((item) => item.entity_id === ALIAS_ENTITY_FALLBACK)?.entity_id ||
        entityData[0]?.entity_id ||
        ''
    }
  } catch (error) {
    showToast(`加载主数据值索引失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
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

/* ----------------------------- ES 同步源管理 ----------------------------- */

const sourceModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  columns: [] as string[],
  columnsLoading: false,
  form: {
    source_id: '',
    entity_id: '',
    object_id: '',
    value_col: '',
    role_pool_ids: [] as string[],
  },
})

function openSourceModal(source?: MasterValueSourceRecord): void {
  sourceModal.error = ''
  sourceModal.columns = []
  if (source) {
    sourceModal.mode = 'edit'
    sourceModal.form.source_id = source.source_id
    sourceModal.form.entity_id = source.entity_id
    sourceModal.form.object_id = source.object_id
    sourceModal.form.value_col = source.value_col
    sourceModal.form.role_pool_ids = [...(source.role_pool_ids || [])]
    void loadObjectColumns(source.object_id)
  } else {
    sourceModal.mode = 'create'
    sourceModal.form.source_id = ''
    sourceModal.form.entity_id =
      aliasEntityFilter.value || entities.value[0]?.entity_id || ''
    sourceModal.form.object_id = ''
    sourceModal.form.value_col = ''
    sourceModal.form.role_pool_ids = []
  }
  sourceModal.open = true
}

async function loadObjectColumns(objectId: string): Promise<void> {
  const obj = objects.value.find((item) => item.obj_id === objectId)
  if (!obj) {
    sourceModal.columns = []
    return
  }
  sourceModal.columnsLoading = true
  try {
    const result = await api.dryRunObject(
      obj.sql_template,
      obj.datasource_id || 'ds_default_pg',
    )
    sourceModal.columns = result.valid && Array.isArray(result.columns) ? result.columns : []
  } catch {
    sourceModal.columns = []
  } finally {
    sourceModal.columnsLoading = false
  }
}

function toggleRolePool(poolId: string): void {
  const index = sourceModal.form.role_pool_ids.indexOf(poolId)
  if (index >= 0) sourceModal.form.role_pool_ids.splice(index, 1)
  else sourceModal.form.role_pool_ids.push(poolId)
}

async function saveSource(): Promise<void> {
  if (sourceModal.saving) return
  sourceModal.error = ''
  const sourceId = sourceModal.form.source_id.trim()
  const entityId = sourceModal.form.entity_id
  const objectId = sourceModal.form.object_id
  const valueCol = sourceModal.form.value_col.trim()
  if (!sourceId) {
    sourceModal.error = 'source_id 不能为空'
    return
  }
  if (!entityId) {
    sourceModal.error = '请选择绑定实体'
    return
  }
  if (!objectId) {
    sourceModal.error = '请选择物理数据对象'
    return
  }
  if (!valueCol) {
    sourceModal.error = '值列（value_col）不能为空'
    return
  }
  sourceModal.saving = true
  try {
    const payload = {
      source_id: sourceId,
      entity_id: entityId,
      object_id: objectId,
      value_col: valueCol,
      role_pool_ids: [...sourceModal.form.role_pool_ids],
    }
    if (sourceModal.mode === 'create') {
      await api.createMasterSource(payload)
      showToast(`主数据值索引源「${sourceId}」已创建`)
    } else {
      await api.updateMasterSource(sourceId, {
        object_id: objectId,
        value_col: valueCol,
        role_pool_ids: payload.role_pool_ids,
      })
      showToast(`主数据值索引源「${sourceId}」已更新`)
    }
    sourceModal.open = false
    await loadAll()
  } catch (error) {
    sourceModal.error = errorMessage(error)
  } finally {
    sourceModal.saving = false
  }
}

async function deleteSource(source: MasterValueSourceRecord): Promise<void> {
  if (!window.confirm(`确认删除主数据值源「${source.source_id}」？`)) return
  try {
    await api.deleteMasterSource(source.source_id)
    showToast('主数据值源已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

async function syncSource(source: MasterValueSourceRecord): Promise<void> {
  if (syncingSourceId.value) return
  syncingSourceId.value = source.source_id
  try {
    const result = await api.syncMasterSource(source.source_id)
    showToast(
      `「${source.source_id}」已同步至 ES 索引 ${result.index_name}（文档 ${result.indexed_count} 条，别名 ${result.alias_count} 个）`,
    )
    await loadAll()
  } catch (error) {
    showToast(`同步 ES 失败：${errorMessage(error)}`, 'error')
  } finally {
    syncingSourceId.value = ''
  }
}

async function syncAllSources(): Promise<void> {
  if (syncingAll.value) return
  if (!sources.value.length) {
    showToast('暂无可同步的主数据值源', 'error')
    return
  }
  syncingAll.value = true
  let successCount = 0
  try {
    for (const source of sources.value) {
      await api.syncMasterSource(source.source_id)
      successCount += 1
    }
    showToast(`一键同步 ES 完成：成功同步 ${successCount} 个主数据值源`)
    await loadAll()
  } catch (error) {
    showToast(`一键同步 ES 失败：${errorMessage(error)}`, 'error')
    if (successCount > 0) await loadAll()
  } finally {
    syncingAll.value = false
  }
}

/* ----------------------------- 企业别名管理 ----------------------------- */

const aliasForm = reactive({
  alias_text: '',
  canonical_value: '',
  saving: false,
})

async function createAlias(): Promise<void> {
  if (aliasForm.saving) return
  const aliasText = aliasForm.alias_text.trim()
  const canonicalValue = aliasForm.canonical_value.trim()
  if (!aliasText || !canonicalValue) {
    showToast('别名与企业规范全称均不能为空', 'error')
    return
  }
  aliasForm.saving = true
  try {
    await api.createMasterAlias({
      entity_id: aliasEntityFilter.value,
      alias_text: aliasText,
      canonical_value: canonicalValue,
    })
    showToast(`企业别名「${aliasText}」已保存`)
    aliasForm.alias_text = ''
    aliasForm.canonical_value = ''
    await loadAll()
  } catch (error) {
    showToast(`保存别名失败：${errorMessage(error)}`, 'error')
  } finally {
    aliasForm.saving = false
  }
}

async function deleteAlias(alias: MasterAliasRecord): Promise<void> {
  if (!window.confirm(`确认删除企业别名「${alias.alias_text}」？`)) return
  try {
    await api.deleteMasterAlias(alias.alias_id)
    showToast('企业别名已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除别名失败：${errorMessage(error)}`, 'error')
  }
}

const batchForm = reactive({
  text: '',
  importing: false,
})

async function batchImportAliases(): Promise<void> {
  if (batchForm.importing) return
  const text = batchForm.text.trim()
  if (!text) {
    showToast('请粘贴要导入的别名映射，每行一条：简称 -> 企业规范全称', 'error')
    return
  }
  batchForm.importing = true
  try {
    const result = await api.batchImportMasterAliases({
      entity_id: aliasEntityFilter.value,
      text,
    })
    const imported = Number(result.imported_count || result.count || 0)
    showToast(`批量导入完成：本次导入 ${imported} 条企业别名`)
    batchForm.text = ''
    await loadAll()
  } catch (error) {
    showToast(`批量导入失败：${errorMessage(error)}`, 'error')
  } finally {
    batchForm.importing = false
  }
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="主数据值索引与企业别名"
      description="管理高基数主数据值 ES 同步源（绑定实体、物理对象、值列与可绑定角色字段池）及企业简称别名库，支持批量粘贴导入与一键同步 ES 实体值索引。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        同步源 <span class="font-semibold text-slate-900">{{ sources.length }}</span>
      </span>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        企业别名 <span class="font-semibold text-slate-900">{{ aliases.length }}</span>
      </span>
      <button
        type="button"
        :disabled="syncingAll"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700 disabled:opacity-50"
        @click="syncAllSources"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="syncingAll ? 'spin' : ''" />
        {{ syncingAll ? '同步中…' : '一键同步 ES' }}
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

    <!-- 高基数 ES 同步源 -->
    <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">高基数 ES 同步源</div>
          <p class="mt-0.5 text-xs text-slate-500">
            只读拉取目标列去重值并合并企业别名，写入 ES 实体值索引；角色字段池声明该主体可绑定的语义字段。
          </p>
        </div>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
          @click="openSourceModal()"
        >
          <Plus class="h-3.5 w-3.5" />
          新增同步源
        </button>
      </div>

      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">同步源</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">绑定实体 / 物理对象</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">值列</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">角色语义字段池</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">最近同步</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr
              v-for="source in sources"
              :key="source.source_id"
              class="align-top hover:bg-slate-50/60"
            >
              <td class="min-w-[150px] px-4 py-3">
                <div class="font-medium text-slate-800">
                  {{ entityName(source.entity_id) }}
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ source.source_id }}</div>
              </td>
              <td class="min-w-[200px] px-4 py-3">
                <div class="text-xs text-slate-700">{{ objectName(source.object_id) }}</div>
                <div class="mt-0.5 font-mono text-[11px] text-slate-400">
                  {{ source.entity_id }} · {{ source.object_id }}
                </div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <code class="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                  {{ source.value_col }}
                </code>
              </td>
              <td class="min-w-[220px] px-4 py-3">
                <div v-if="source.role_pool_ids && source.role_pool_ids.length" class="flex flex-wrap gap-1">
                  <span
                    v-for="poolId in source.role_pool_ids"
                    :key="poolId"
                    class="rounded-full border border-indigo-100 bg-indigo-50 px-2 py-0.5 text-[11px] text-indigo-700"
                  >
                    {{ poolLabel(poolId) }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400">未绑定角色字段</span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-xs text-slate-600">
                {{ formatTime(source.last_synced_at) }}
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  type="button"
                  :disabled="syncingSourceId === source.source_id"
                  class="mr-3 rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1 text-xs font-medium text-blue-700 transition hover:bg-blue-100 disabled:opacity-50"
                  @click="syncSource(source)"
                >
                  {{ syncingSourceId === source.source_id ? '同步中…' : '同步 ES' }}
                </button>
                <button
                  type="button"
                  class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800"
                  @click="openSourceModal(source)"
                >
                  编辑
                </button>
                <button
                  type="button"
                  class="text-xs font-medium text-rose-500 hover:text-rose-700"
                  @click="deleteSource(source)"
                >
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="sources.length === 0">
              <td colspan="6" class="px-4 py-8 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无主数据值同步源，请点击「新增同步源」' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 企业简称别名表 -->
    <div class="rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="flex items-center gap-2 text-sm font-semibold text-slate-800">
            <Tags class="h-4 w-4 text-blue-600" />
            企业简称别名表
            <span class="text-xs font-normal text-slate-400">
              当前实体 {{ filteredAliases.length }} 条
            </span>
          </div>
          <p class="mt-0.5 text-xs text-slate-500">
            维护「简称 / 别名 → 企业规范全称」映射，同步 ES 时自动合并为别名列表；支持粘贴文本批量导入。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <label class="text-xs text-slate-500">别名所属实体</label>
          <select
            v-model="aliasEntityFilter"
            class="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
          >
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

      <div class="grid grid-cols-1 gap-4 p-4 xl:grid-cols-[300px_minmax(0,1fr)]">
        <!-- 单条新增 -->
        <div class="space-y-3 rounded-xl border border-slate-200 bg-slate-50/60 p-3.5">
          <div class="text-xs font-semibold text-slate-700">新增企业别名</div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-slate-500">简称 / 别名 *</label>
            <input
              v-model="aliasForm.alias_text"
              type="text"
              placeholder="例如 招行"
              class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            />
          </div>
          <div>
            <label class="mb-1 block text-[11px] font-medium text-slate-500">企业规范全称 *</label>
            <input
              v-model="aliasForm.canonical_value"
              type="text"
              placeholder="例如 招商银行股份有限公司"
              class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              @keydown.enter="createAlias"
            />
          </div>
          <button
            type="button"
            :disabled="aliasForm.saving"
            class="w-full rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-50"
            @click="createAlias"
          >
            {{ aliasForm.saving ? '保存中…' : '新增别名' }}
          </button>
        </div>

        <!-- 批量粘贴导入 + 别名列表 -->
        <div class="space-y-3">
          <div class="rounded-xl border border-slate-200 bg-slate-50/60 p-3.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="text-xs font-semibold text-slate-700">批量粘贴导入</div>
              <span class="text-[11px] text-slate-400">
                每行一条：简称 -&gt; 企业规范全称（或英文逗号分隔）
              </span>
            </div>
            <textarea
              v-model="batchForm.text"
              rows="3"
              placeholder="招行 -> 招商银行股份有限公司&#10;中金 -> 中国国际金融股份有限公司"
              class="mt-2 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/15"
            ></textarea>
            <div class="mt-2 flex justify-end">
              <button
                type="button"
                :disabled="batchForm.importing"
                class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-50"
                @click="batchImportAliases"
              >
                <Plus class="h-3.5 w-3.5" />
                {{ batchForm.importing ? '导入中…' : '批量导入别名' }}
              </button>
            </div>
          </div>

          <div class="overflow-hidden rounded-xl border border-slate-200">
            <div class="custom-scrollbar max-h-[320px] overflow-y-auto">
              <table class="min-w-full text-sm">
                <thead class="sticky top-0 bg-slate-50 text-slate-600">
                  <tr>
                    <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">企业简称 / 别名</th>
                    <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">企业规范全称</th>
                    <th class="whitespace-nowrap px-3 py-2 text-right text-xs font-medium">操作</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-slate-100">
                  <tr
                    v-for="alias in filteredAliases"
                    :key="alias.alias_id"
                    class="hover:bg-slate-50/60"
                  >
                    <td class="whitespace-nowrap px-3 py-2">
                      <span class="rounded-full border border-blue-200 bg-blue-50 px-2 py-0.5 text-[11px] font-medium text-blue-700">
                        {{ alias.alias_text }}
                      </span>
                    </td>
                    <td class="px-3 py-2 text-xs text-slate-700">{{ alias.canonical_value }}</td>
                    <td class="whitespace-nowrap px-3 py-2 text-right">
                      <button
                        type="button"
                        class="text-xs font-medium text-rose-500 hover:text-rose-700"
                        @click="deleteAlias(alias)"
                      >
                        删除
                      </button>
                    </td>
                  </tr>
                  <tr v-if="filteredAliases.length === 0">
                    <td colspan="3" class="px-3 py-8 text-center text-xs text-slate-400">
                      当前实体暂无企业简称别名
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 同步源弹窗 -->
    <div
      v-if="sourceModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-sm"
      @click.self="sourceModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ sourceModal.mode === 'create' ? '新增主数据值同步源' : '编辑主数据值同步源' }}
          </h3>
          <button
            type="button"
            class="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-slate-100 hover:text-slate-700"
            @click="sourceModal.open = false"
          >
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">同步源 ID *</label>
              <input
                v-model="sourceModal.form.source_id"
                :disabled="sourceModal.mode === 'edit'"
                type="text"
                placeholder="例如 mvs_org_name"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm disabled:bg-slate-100"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">绑定业务实体 *</label>
              <select
                v-model="sourceModal.form.entity_id"
                :disabled="sourceModal.mode === 'edit'"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 disabled:bg-slate-100"
              >
                <option value="">请选择实体</option>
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
              <label class="mb-1 block text-xs font-medium text-slate-600">物理数据对象 *</label>
              <select
                v-model="sourceModal.form.object_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700"
                @change="loadObjectColumns(sourceModal.form.object_id)"
              >
                <option value="">请选择物理对象</option>
                <option
                  v-for="obj in objects"
                  :key="obj.obj_id"
                  :value="obj.obj_id"
                >
                  {{ obj.obj_name }}（{{ obj.obj_id }} / {{ obj.datasource_id || 'ds_default_pg' }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">值列（value_col）*</label>
              <input
                v-model="sourceModal.form.value_col"
                list="master-value-col-options"
                type="text"
                placeholder="例如 org_name"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm"
              />
              <datalist id="master-value-col-options">
                <option v-for="col in sourceModal.columns" :key="col" :value="col" />
              </datalist>
              <div class="mt-1 text-[11px] text-slate-500">
                <span v-if="sourceModal.columnsLoading">正在读取对象输出列…</span>
                <span v-else-if="sourceModal.columns.length">
                  可选列：{{ sourceModal.columns.join(' / ') }}
                </span>
                <span v-else>选择物理对象后自动读取输出列</span>
              </div>
            </div>
          </div>

          <div>
            <div class="mb-1.5 flex items-center justify-between">
              <label class="block text-xs font-medium text-slate-600">
                可绑定的角色语义字段池（role_pool_ids）
              </label>
              <span class="text-[11px] text-slate-400">
                已选 {{ sourceModal.form.role_pool_ids.length }} 个
              </span>
            </div>
            <div class="custom-scrollbar max-h-44 space-y-1 overflow-y-auto rounded-xl border border-slate-200 bg-slate-50/60 p-2">
              <label
                v-for="pool in pools"
                :key="pool.pool_id"
                class="flex cursor-pointer items-center gap-2 rounded-lg px-2 py-1.5 text-xs transition hover:bg-white"
              >
                <input
                  type="checkbox"
                  class="h-3.5 w-3.5 rounded border-slate-300 accent-blue-600"
                  :checked="sourceModal.form.role_pool_ids.includes(pool.pool_id)"
                  @change="toggleRolePool(pool.pool_id)"
                />
                <span class="font-medium text-slate-700">{{ pool.pool_name }}</span>
                <span class="font-mono text-[10px] text-slate-400">{{ pool.pool_id }}</span>
              </label>
            </div>
          </div>

          <div v-if="sourceModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ sourceModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="sourceModal.open = false"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="sourceModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveSource"
          >
            {{ sourceModal.saving ? '保存中…' : '保存同步源' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
