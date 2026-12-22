<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ArrowLeftRight, BookOpen, Plus, RefreshCw, X } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  DatasourceOut,
  DictionaryItemRecord,
  DictionaryRecord,
  DictionaryTranslationPreviewRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

const dictionaries = ref<DictionaryRecord[]>([])
const datasources = ref<DatasourceOut[]>([])
const objects = ref<DataObjectOut[]>([])
const loading = ref(false)
const selectedDictId = ref('')
const selectedItemId = ref<number | null>(null)

const selectedDict = computed<DictionaryRecord | null>(
  () => dictionaries.value.find((item) => item.dict_id === selectedDictId.value) || null,
)

const selectedItem = computed<DictionaryItemRecord | null>(() => {
  if (!selectedDict.value || selectedItemId.value === null) return null
  return (selectedDict.value.items || []).find((item) => item.item_id === selectedItemId.value) || null
})

const totalItems = computed(() =>
  dictionaries.value.reduce((total, dict) => total + (dict.items?.length || 0), 0),
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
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

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [dictData, dsData, objectData] = await Promise.all([
      api.listDictionaries(),
      api.listDatasources(),
      api.listObjects(),
    ])
    dictionaries.value = dictData
    datasources.value = dsData
    objects.value = objectData
    if (
      !selectedDictId.value ||
      !dictData.some((item) => item.dict_id === selectedDictId.value)
    ) {
      selectedDictId.value =
        dictData.find((item) => item.dict_id === 'dict_trade_side')?.dict_id ||
        dictData[0]?.dict_id ||
        ''
    }
    ensureSelectedItem()
  } catch (error) {
    showToast(`加载标准字典失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function ensureSelectedItem(): void {
  const dict = selectedDict.value
  if (!dict) {
    selectedItemId.value = null
    return
  }
  const items = dict.items || []
  if (!items.length) {
    selectedItemId.value = null
    return
  }
  if (selectedItemId.value === null || !items.some((item) => item.item_id === selectedItemId.value)) {
    const buy = items.find((item) => item.logical_code === 'BUY')
    selectedItemId.value = (buy || items[0]).item_id
  }
}

function selectDictionary(dictId: string): void {
  selectedDictId.value = dictId
  selectedItemId.value = null
  ensureSelectedItem()
  previewForm.text = ''
  previewResult.value = null
}

function selectItem(itemId: number): void {
  selectedItemId.value = itemId
  previewForm.text = ''
  previewResult.value = null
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

/* ----------------------------- 字典 CRUD ----------------------------- */

const dictModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: { dict_id: '', dict_name: '', description: '' },
})

function openDictModal(dict?: DictionaryRecord): void {
  dictModal.error = ''
  if (dict) {
    dictModal.mode = 'edit'
    dictModal.form.dict_id = dict.dict_id
    dictModal.form.dict_name = dict.dict_name
    dictModal.form.description = dict.description || ''
  } else {
    dictModal.mode = 'create'
    dictModal.form.dict_id = ''
    dictModal.form.dict_name = ''
    dictModal.form.description = ''
  }
  dictModal.open = true
}

async function saveDictionary(): Promise<void> {
  if (dictModal.saving) return
  dictModal.error = ''
  const dictId = dictModal.form.dict_id.trim()
  const dictName = dictModal.form.dict_name.trim()
  if (!dictId) {
    dictModal.error = '字典 ID 不能为空'
    return
  }
  if (!dictName) {
    dictModal.error = '字典名称不能为空'
    return
  }
  dictModal.saving = true
  try {
    if (dictModal.mode === 'create') {
      await api.createDictionary({
        dict_id: dictId,
        dict_name: dictName,
        description: dictModal.form.description.trim(),
      })
      showToast(`标准字典「${dictName}」已创建`)
      selectedDictId.value = dictId
    } else {
      await api.updateDictionary(dictId, {
        dict_name: dictName,
        description: dictModal.form.description.trim(),
      })
      showToast(`标准字典「${dictName}」已更新`)
    }
    dictModal.open = false
    await loadAll()
  } catch (error) {
    dictModal.error = errorMessage(error)
  } finally {
    dictModal.saving = false
  }
}

async function deleteDictionary(dict: DictionaryRecord): Promise<void> {
  if (!window.confirm(`确认删除标准字典「${dict.dict_name}」（含全部字典项与覆盖值）？`)) return
  try {
    await api.deleteDictionary(dict.dict_id)
    showToast('标准字典已删除')
    if (selectedDictId.value === dict.dict_id) selectedDictId.value = ''
    await loadAll()
  } catch (error) {
    showToast(`删除字典失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 字典项 CRUD ----------------------------- */

const itemModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  item_id: 0,
  saving: false,
  error: '',
  form: {
    logical_code: '',
    display_label: '',
    synonyms_text: '',
    default_physical_value: '',
  },
})

function openItemModal(item?: DictionaryItemRecord): void {
  if (!selectedDict.value) return
  itemModal.error = ''
  if (item) {
    itemModal.mode = 'edit'
    itemModal.item_id = item.item_id
    itemModal.form.logical_code = item.logical_code
    itemModal.form.display_label = item.display_label
    itemModal.form.synonyms_text = (item.synonyms || []).join(', ')
    itemModal.form.default_physical_value = item.default_physical_value
  } else {
    itemModal.mode = 'create'
    itemModal.item_id = 0
    itemModal.form.logical_code = ''
    itemModal.form.display_label = ''
    itemModal.form.synonyms_text = ''
    itemModal.form.default_physical_value = ''
  }
  itemModal.open = true
}

async function saveItem(): Promise<void> {
  if (itemModal.saving || !selectedDict.value) return
  itemModal.error = ''
  const logicalCode = itemModal.form.logical_code.trim()
  const displayLabel = itemModal.form.display_label.trim()
  const defaultPhysical = itemModal.form.default_physical_value.trim()
  if (!logicalCode) {
    itemModal.error = '逻辑码不能为空'
    return
  }
  if (!displayLabel) {
    itemModal.error = '标准中文名不能为空'
    return
  }
  if (!defaultPhysical) {
    itemModal.error = '默认物理值不能为空'
    return
  }
  itemModal.saving = true
  try {
    const payload = {
      logical_code: logicalCode,
      display_label: displayLabel,
      synonyms: parseSynonyms(itemModal.form.synonyms_text),
      default_physical_value: defaultPhysical,
    }
    if (itemModal.mode === 'create') {
      const created = await api.createDictionaryItem(selectedDict.value.dict_id, payload)
      selectedItemId.value = created.item_id
      showToast(`字典项「${displayLabel}」已创建`)
    } else {
      await api.updateDictionaryItem(
        selectedDict.value.dict_id,
        itemModal.item_id,
        payload,
      )
      showToast(`字典项「${displayLabel}」已更新`)
    }
    itemModal.open = false
    await loadAll()
  } catch (error) {
    itemModal.error = errorMessage(error)
  } finally {
    itemModal.saving = false
  }
}

async function deleteItem(item: DictionaryItemRecord): Promise<void> {
  if (!selectedDict.value) return
  if (!window.confirm(`确认删除字典项「${item.display_label}」（${item.logical_code}）及其全部物理值覆盖？`)) {
    return
  }
  try {
    await api.deleteDictionaryItem(selectedDict.value.dict_id, item.item_id)
    showToast('字典项已删除')
    if (selectedItemId.value === item.item_id) selectedItemId.value = null
    await loadAll()
  } catch (error) {
    showToast(`删除字典项失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 分源物理值覆盖 ----------------------------- */

const overrideForm = reactive({
  datasource_id: '',
  object_id: '',
  physical_value: '',
  saving: false,
  error: '',
})

async function saveOverride(): Promise<void> {
  if (!selectedDict.value || !selectedItem.value || overrideForm.saving) return
  overrideForm.error = ''
  const datasourceId = overrideForm.datasource_id.trim()
  const physicalValue = overrideForm.physical_value.trim()
  if (!datasourceId) {
    overrideForm.error = '请选择或输入数据源 ID'
    return
  }
  if (!physicalValue) {
    overrideForm.error = '覆盖物理值不能为空'
    return
  }
  overrideForm.saving = true
  try {
    await api.createDictionaryOverride(
      selectedDict.value.dict_id,
      selectedItem.value.item_id,
      {
        datasource_id: datasourceId,
        object_id: overrideForm.object_id || null,
        physical_value: physicalValue,
      },
    )
    showToast(`已保存 ${datasourceId} 物理值覆盖：${physicalValue}`)
    overrideForm.physical_value = ''
    overrideForm.error = ''
    await loadAll()
  } catch (error) {
    overrideForm.error = errorMessage(error)
  } finally {
    overrideForm.saving = false
  }
}

async function deleteOverride(overrideId: number): Promise<void> {
  if (!selectedDict.value || !selectedItem.value) return
  if (!window.confirm('确认删除该物理值覆盖配置？')) return
  try {
    await api.deleteDictionaryOverride(
      selectedDict.value.dict_id,
      selectedItem.value.item_id,
      overrideId,
    )
    showToast('物理值覆盖已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除覆盖失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 正反向翻译实时测试条 ----------------------------- */

const previewForm = reactive({
  text: '',
  datasource_id: '',
  object_id: '',
  loading: false,
})
const previewResult = ref<DictionaryTranslationPreviewRecord | null>(null)

async function runPreview(): Promise<void> {
  if (!selectedDict.value || previewForm.loading) return
  const text = previewForm.text.trim()
  if (!text) {
    showToast('请输入逻辑码 / 中文名 / 同义词 / 物理值', 'error')
    return
  }
  previewForm.loading = true
  try {
    previewResult.value = await api.previewDictionaryTranslation(selectedDict.value.dict_id, {
      text_or_code: text,
      datasource_id: previewForm.datasource_id || null,
      object_id: previewForm.object_id || null,
    })
  } catch (error) {
    previewResult.value = null
    showToast(`翻译预览失败：${errorMessage(error)}`, 'error')
  } finally {
    previewForm.loading = false
  }
}

function directionLabel(direction?: string): string {
  if (direction === 'LOGICAL_TO_PHYSICAL') return '逻辑语义 → 物理值'
  if (direction === 'PHYSICAL_TO_LOGICAL') return '物理值 → 业务中文'
  return '未命中'
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="标准字典管理"
      description="维护标准字典的逻辑码、中文名、业务同义词与分数据源物理值覆盖并内置正反向翻译预览，为枚举过滤翻译与口径对齐提供统一码表。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        字典 <span class="font-semibold text-slate-900">{{ dictionaries.length }}</span>
      </span>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        字典项 <span class="font-semibold text-slate-900">{{ totalItems }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openDictModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增字典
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

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-[260px_minmax(0,1fr)]">
      <!-- 左侧字典列表 -->
      <div class="space-y-2">
        <div
          v-for="dict in dictionaries"
          :key="dict.dict_id"
          role="button"
          tabindex="0"
          class="cursor-pointer rounded-2xl border bg-white p-3.5 shadow-sm transition"
          :class="
            selectedDictId === dict.dict_id
              ? 'border-blue-300 ring-2 ring-blue-100'
              : 'border-slate-200 hover:border-blue-200'
          "
          @click="selectDictionary(dict.dict_id)"
          @keydown.enter="selectDictionary(dict.dict_id)"
        >
          <div class="flex items-start justify-between gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <BookOpen class="h-4 w-4 shrink-0 text-blue-600" />
              <span class="truncate text-sm font-semibold text-slate-800">{{ dict.dict_name }}</span>
            </div>
            <span class="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-500">
              {{ dict.items?.length || 0 }} 项
            </span>
          </div>
          <div class="mt-1 font-mono text-[11px] text-blue-600">{{ dict.dict_id }}</div>
          <div v-if="dict.description" class="mt-1 line-clamp-2 text-[11px] leading-relaxed text-slate-400">
            {{ dict.description }}
          </div>
        </div>
        <div
          v-if="!loading && dictionaries.length === 0"
          class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-xs text-slate-400"
        >
          暂无标准字典
        </div>
      </div>

      <!-- 右侧字典项与分源覆盖 -->
      <div v-if="selectedDict" class="space-y-4">
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <h2 class="text-base font-semibold text-slate-900">{{ selectedDict.dict_name }}</h2>
                <span class="font-mono text-[11px] text-blue-600">{{ selectedDict.dict_id }}</span>
              </div>
              <p v-if="selectedDict.description" class="mt-1 text-xs text-slate-500">
                {{ selectedDict.description }}
              </p>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <button
                type="button"
                class="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                @click="openDictModal(selectedDict)"
              >
                编辑字典
              </button>
              <button
                type="button"
                class="rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-xs font-medium text-rose-600 transition hover:bg-rose-50"
                @click="deleteDictionary(selectedDict)"
              >
                删除字典
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700"
                @click="openItemModal()"
              >
                <Plus class="h-3.5 w-3.5" />
                新增字典项
              </button>
            </div>
          </div>

          <div class="custom-scrollbar mt-4 overflow-x-auto">
            <table class="min-w-full text-sm">
              <thead class="bg-slate-50 text-slate-600">
                <tr>
                  <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">逻辑码</th>
                  <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">标准中文名</th>
                  <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">业务同义词</th>
                  <th class="whitespace-nowrap px-3 py-2 text-left text-xs font-medium">默认物理值</th>
                  <th class="whitespace-nowrap px-3 py-2 text-center text-xs font-medium">覆盖数</th>
                  <th class="whitespace-nowrap px-3 py-2 text-right text-xs font-medium">操作</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                <tr
                  v-for="item in selectedDict.items || []"
                  :key="item.item_id"
                  class="cursor-pointer align-top transition hover:bg-slate-50/60"
                  :class="selectedItemId === item.item_id ? 'bg-blue-50/50' : ''"
                  @click="selectItem(item.item_id)"
                >
                  <td class="whitespace-nowrap px-3 py-2.5">
                    <code class="rounded-md border border-blue-100 bg-blue-50 px-2 py-0.5 font-mono text-[11px] text-blue-700">
                      {{ item.logical_code }}
                    </code>
                  </td>
                  <td class="whitespace-nowrap px-3 py-2.5 font-medium text-slate-800">
                    {{ item.display_label }}
                  </td>
                  <td class="min-w-[180px] px-3 py-2.5">
                    <div v-if="item.synonyms && item.synonyms.length" class="flex flex-wrap gap-1">
                      <span
                        v-for="syn in item.synonyms"
                        :key="syn"
                        class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600"
                      >
                        {{ syn }}
                      </span>
                    </div>
                    <span v-else class="text-xs text-slate-400">-</span>
                  </td>
                  <td class="whitespace-nowrap px-3 py-2.5">
                    <code class="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                      {{ item.default_physical_value }}
                    </code>
                  </td>
                  <td class="whitespace-nowrap px-3 py-2.5 text-center font-mono text-xs text-slate-600">
                    {{ item.overrides?.length || 0 }}
                  </td>
                  <td class="whitespace-nowrap px-3 py-2.5 text-right">
                    <button
                      type="button"
                      class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800"
                      @click.stop="openItemModal(item)"
                    >
                      编辑
                    </button>
                    <button
                      type="button"
                      class="text-xs font-medium text-rose-500 hover:text-rose-700"
                      @click.stop="deleteItem(item)"
                    >
                      删除
                    </button>
                  </td>
                </tr>
                <tr v-if="!selectedDict.items || selectedDict.items.length === 0">
                  <td colspan="6" class="px-3 py-8 text-center text-xs text-slate-400">
                    该字典暂无字典项，请点击「新增字典项」
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- 分数据源 / 对象物理值覆盖矩阵 -->
        <div
          v-if="selectedItem"
          class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
        >
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
            <div>
              <div class="text-sm font-semibold text-slate-800">
                分数据源 / 对象物理值覆盖矩阵
                <span class="ml-1 font-mono text-[11px] font-normal text-blue-600">
                  {{ selectedDict.dict_id }} · {{ selectedItem.logical_code }}（{{ selectedItem.display_label }}）
                </span>
              </div>
              <p class="mt-0.5 text-xs text-slate-500">
                优先级：object_id 覆盖值 &gt; datasource_id 覆盖值 &gt; 默认物理值
                <code class="ml-1 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                  {{ selectedItem.default_physical_value }}
                </code>
              </p>
            </div>
          </div>

          <div class="overflow-x-auto">
            <table class="min-w-full text-sm">
              <thead class="bg-slate-50 text-slate-600">
                <tr>
                  <th class="whitespace-nowrap px-4 py-2 text-left text-xs font-medium">数据源</th>
                  <th class="whitespace-nowrap px-4 py-2 text-left text-xs font-medium">限定对象（可空）</th>
                  <th class="whitespace-nowrap px-4 py-2 text-left text-xs font-medium">覆盖物理值</th>
                  <th class="whitespace-nowrap px-4 py-2 text-right text-xs font-medium">操作</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                <tr
                  v-for="override in selectedItem.overrides || []"
                  :key="override.override_id"
                  class="hover:bg-slate-50/60"
                >
                  <td class="whitespace-nowrap px-4 py-2.5 font-mono text-xs text-slate-700">
                    {{ override.datasource_id }}
                  </td>
                  <td class="whitespace-nowrap px-4 py-2.5 font-mono text-xs text-slate-500">
                    {{ override.object_id || '（数据源级覆盖）' }}
                  </td>
                  <td class="whitespace-nowrap px-4 py-2.5">
                    <code class="rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 font-mono text-xs font-semibold text-amber-700">
                      {{ override.physical_value }}
                    </code>
                  </td>
                  <td class="whitespace-nowrap px-4 py-2.5 text-right">
                    <button
                      type="button"
                      class="text-xs font-medium text-rose-500 hover:text-rose-700"
                      @click="deleteOverride(override.override_id)"
                    >
                      删除
                    </button>
                  </td>
                </tr>
                <tr v-if="!selectedItem.overrides || selectedItem.overrides.length === 0">
                  <td colspan="4" class="px-4 py-6 text-center text-xs text-slate-400">
                    暂无分源物理值覆盖，当前全部数据源均使用默认物理值
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="grid grid-cols-1 gap-2 border-t border-slate-100 bg-slate-50/60 p-3 sm:grid-cols-[1fr_1fr_1fr_auto]">
            <div>
              <label class="mb-1 block text-[11px] font-medium text-slate-500">数据源 ID *</label>
              <input
                v-model="overrideForm.datasource_id"
                list="dictionary-datasource-options"
                type="text"
                placeholder="例如 ds_mysql_risk"
                class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              />
              <datalist id="dictionary-datasource-options">
                <option v-for="ds in datasources" :key="ds.ds_id" :value="ds.ds_id" />
              </datalist>
            </div>
            <div>
              <label class="mb-1 block text-[11px] font-medium text-slate-500">限定对象（可空）</label>
              <input
                v-model="overrideForm.object_id"
                list="dictionary-object-options"
                type="text"
                placeholder="全局留空 / 如 obj_prod_valuation"
                class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              />
              <datalist id="dictionary-object-options">
                <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id" />
              </datalist>
            </div>
            <div>
              <label class="mb-1 block text-[11px] font-medium text-slate-500">覆盖物理值 *</label>
              <input
                v-model="overrideForm.physical_value"
                type="text"
                placeholder="例如 1"
                class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
              />
            </div>
            <div class="flex items-end">
              <button
                type="button"
                :disabled="overrideForm.saving"
                class="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-50"
                @click="saveOverride"
              >
                {{ overrideForm.saving ? '保存中…' : '新增/更新覆盖' }}
              </button>
            </div>
          </div>
          <div v-if="overrideForm.error" class="border-t border-rose-100 bg-rose-50 px-4 py-2 text-xs text-rose-700">
            {{ overrideForm.error }}
          </div>
        </div>

        <!-- 正反向翻译实时测试条 -->
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
          <div class="flex items-center gap-2">
            <ArrowLeftRight class="h-4 w-4 text-blue-600" />
            <h3 class="text-sm font-semibold text-slate-800">正反向翻译实时测试条</h3>
            <span class="text-[11px] text-slate-400">输入逻辑码 / 标准中文 / 同义词 / 物理值，实时验证翻译结果</span>
          </div>
          <div class="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-[1fr_170px_170px_auto]">
            <input
              v-model="previewForm.text"
              type="text"
              placeholder="例如 BUY / 买入 / 做多 / 1"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              @keydown.enter="runPreview"
            />
            <select
              v-model="previewForm.datasource_id"
              class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option value="">默认物理值（不限数据源）</option>
              <option v-for="ds in datasources" :key="ds.ds_id" :value="ds.ds_id">
                {{ ds.ds_name || ds.ds_id }}（{{ ds.ds_id }}）
              </option>
            </select>
            <select
              v-model="previewForm.object_id"
              class="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 text-xs text-slate-700 focus:border-blue-500 focus:outline-none"
            >
              <option value="">不限物理对象</option>
              <option v-for="obj in objects" :key="obj.obj_id" :value="obj.obj_id">
                {{ obj.obj_name }}（{{ obj.obj_id }}）
              </option>
            </select>
            <button
              type="button"
              :disabled="previewForm.loading || !selectedDict"
              class="rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-blue-700 disabled:opacity-50"
              @click="runPreview"
            >
              {{ previewForm.loading ? '翻译中…' : '实时翻译' }}
            </button>
          </div>

          <div
            v-if="previewResult"
            class="mt-3 rounded-xl border px-3 py-2.5 text-xs"
            :class="
              previewResult.matched
                ? 'border-blue-200 bg-blue-50/60 text-slate-700'
                : 'border-amber-200 bg-amber-50 text-amber-800'
            "
          >
            <div class="flex flex-wrap items-center gap-2">
              <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-600">
                {{ directionLabel(previewResult.direction) }}
              </span>
              <span v-if="previewResult.matched" class="font-medium text-emerald-700">匹配成功</span>
              <span v-else class="font-medium text-amber-700">未命中（安全原样返回）</span>
            </div>
            <div v-if="previewResult.matched" class="mt-2 grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div>
                <div class="text-[10px] text-slate-400">逻辑码</div>
                <code class="font-mono text-[11px] text-slate-700">{{ previewResult.logical_code || '-' }}</code>
              </div>
              <div>
                <div class="text-[10px] text-slate-400">标准中文</div>
                <div class="text-[11px] font-medium text-slate-800">{{ previewResult.display_label || '-' }}</div>
              </div>
              <div>
                <div class="text-[10px] text-slate-400">解析物理值</div>
                <code class="font-mono text-[11px] text-blue-700">{{ previewResult.physical_value || '-' }}</code>
              </div>
              <div>
                <div class="text-[10px] text-slate-400">输入原值</div>
                <code class="font-mono text-[11px] text-slate-600">{{ previewResult.input_text }}</code>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div
        v-else
        class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-12 text-center text-sm text-slate-400"
      >
        请选择左侧标准字典查看字典项与分源物理值矩阵
      </div>
    </div>

    <!-- 字典弹窗 -->
    <div
      v-if="dictModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-sm"
      @click.self="dictModal.open = false"
    >
      <div class="fade-in w-full max-w-lg rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ dictModal.mode === 'create' ? '新增标准字典' : '编辑标准字典' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="dictModal.open = false">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="space-y-3 p-5">
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">字典 ID *</label>
            <input
              v-model="dictModal.form.dict_id"
              :disabled="dictModal.mode === 'edit'"
              type="text"
              placeholder="例如 dict_rating"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm disabled:bg-slate-100"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">字典名称 *</label>
            <input
              v-model="dictModal.form.dict_name"
              type="text"
              placeholder="例如 信用评级"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">说明</label>
            <textarea
              v-model="dictModal.form.description"
              rows="2"
              placeholder="字典用途与口径说明"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            ></textarea>
          </div>
          <div v-if="dictModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ dictModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="dictModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="dictModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveDictionary"
          >
            {{ dictModal.saving ? '保存中…' : '保存字典' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 字典项弹窗 -->
    <div
      v-if="itemModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-sm"
      @click.self="itemModal.open = false"
    >
      <div class="fade-in w-full max-w-xl rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ itemModal.mode === 'create' ? '新增字典项' : '编辑字典项' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="itemModal.open = false">
            <X class="h-4 w-4" />
          </button>
        </div>
        <div class="grid grid-cols-1 gap-3 p-5 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">逻辑码 *</label>
            <input
              v-model="itemModal.form.logical_code"
              type="text"
              placeholder="例如 BUY"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">标准中文名 *</label>
            <input
              v-model="itemModal.form.display_label"
              type="text"
              placeholder="例如 买入"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
          </div>
          <div class="sm:col-span-2">
            <label class="mb-1 block text-xs font-medium text-slate-600">业务同义词标签（逗号分隔）</label>
            <input
              v-model="itemModal.form.synonyms_text"
              type="text"
              placeholder="例如 买进, 做多, 建仓"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
            />
            <div class="mt-1.5 flex flex-wrap gap-1">
              <span
                v-for="syn in parseSynonyms(itemModal.form.synonyms_text)"
                :key="syn"
                class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] text-slate-600"
              >
                {{ syn }}
              </span>
            </div>
          </div>
          <div class="sm:col-span-2">
            <label class="mb-1 block text-xs font-medium text-slate-600">默认物理值 *</label>
            <input
              v-model="itemModal.form.default_physical_value"
              type="text"
              placeholder="例如 BUY 或 01"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm"
            />
          </div>
          <div v-if="itemModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 sm:col-span-2">
            {{ itemModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="itemModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="itemModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveItem"
          >
            {{ itemModal.saving ? '保存中…' : '保存字典项' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
