<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Check, Link2, Save, X } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { FieldPoolOut, FieldPoolUpdate } from '@/api/types'
import { showToast } from '@/composables/useToast'

type FieldRole = 'DIMENSION' | 'METRIC' | 'TIME' | 'PRIMARY_KEY'

interface StudioRow {
  mapping_id: number
  pool_id: string
  physical_col: string
  pool_name: string
  pool_desc: string
  synonyms_text: string
  role: FieldRole
  additivity: string
  masking_rule: string
  column_comment: string
  scope_type: string
  original_scope_type: string
  saving: boolean
  dirty: boolean
}

const props = withDefaults(
  defineProps<{
    open: boolean
    objectId: string | null
    objectName?: string
  }>(),
  {
    objectName: '',
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'changed'): void
}>()

const loading = ref(false)
const loadError = ref('')
const rows = ref<StudioRow[]>([])

const roleOptions: Array<{ value: FieldRole; label: string }> = [
  { value: 'DIMENSION', label: '维度' },
  { value: 'METRIC', label: '度量' },
  { value: 'TIME', label: '时间' },
  { value: 'PRIMARY_KEY', label: '主键' },
]

const additivityOptions = [
  { value: 'ADDITIVE', label: 'SUM（完全可加）' },
  { value: 'SEMI_ADDITIVE_LAST', label: 'LAST（时点末值）' },
  { value: 'SEMI_ADDITIVE_AVG', label: 'AVG（时点均值）' },
  { value: 'NON_ADDITIVE', label: 'NONE（不可加）' },
]

const maskingOptions = [
  { value: 'NONE', label: '不脱敏' },
  { value: 'PHONE', label: '手机号' },
  { value: 'ID_CARD', label: '身份证号' },
  { value: 'NAME', label: '姓名' },
  { value: 'EMAIL', label: '邮箱' },
  { value: 'HASH', label: '哈希' },
]

const sharedCount = computed(
  () => rows.value.filter((row) => row.scope_type === 'SHARED_POOL').length,
)

function inferRole(pool: FieldPoolOut, physicalCol: string): FieldRole {
  const dataType = String(pool.data_type || '').toUpperCase()
  if (dataType === 'NUMBER') return 'METRIC'
  if (dataType === 'DATE' || pool.is_time_axis) return 'TIME'
  const col = physicalCol.toLowerCase()
  if (col === 'id' || col.endsWith('_id')) return 'PRIMARY_KEY'
  return 'DIMENSION'
}

function parseSynonyms(text: string): string[] {
  return Array.from(
    new Set(
      String(text || '')
        .split(/[,，\n]/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  )
}

async function loadFields(objectId: string): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const [poolData, mappingData] = await Promise.all([
      api.listPools(),
      api.listMappings(),
    ])
    const poolMap = new Map<string, FieldPoolOut>()
    for (const pool of poolData) poolMap.set(pool.pool_id, pool)
    const nextRows: StudioRow[] = []
    for (const mapping of mappingData) {
      if (mapping.obj_id !== objectId) continue
      const pool = poolMap.get(mapping.pool_id)
      if (!pool) continue
      nextRows.push({
        mapping_id: mapping.mapping_id,
        pool_id: pool.pool_id,
        physical_col: mapping.field_name,
        pool_name: pool.pool_name || pool.column_comment || mapping.field_name,
        pool_desc: pool.pool_desc || '',
        synonyms_text: (pool.synonyms || []).join(', '),
        role: inferRole(pool, mapping.field_name),
        additivity: pool.additivity || 'ADDITIVE',
        masking_rule: pool.masking_rule || 'NONE',
        column_comment: pool.column_comment || '',
        scope_type: pool.scope_type || 'SHARED_POOL',
        original_scope_type: pool.scope_type || 'SHARED_POOL',
        saving: false,
        dirty: false,
      })
    }
    nextRows.sort((a, b) => a.physical_col.localeCompare(b.physical_col))
    rows.value = nextRows
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : String(error)
  } finally {
    loading.value = false
  }
}

function markDirty(row: StudioRow): void {
  row.dirty =
    row.pool_name !== '' &&
    (row.scope_type !== row.original_scope_type || true)
}

function toggleShared(row: StudioRow, shared: boolean): void {
  row.scope_type = shared ? 'SHARED_POOL' : 'LOCAL_FIELD'
  row.dirty = true
}

async function saveRow(row: StudioRow): Promise<void> {
  if (row.saving) return
  const poolName = row.pool_name.trim()
  if (!poolName) {
    showToast('中文业务名不能为空', 'error')
    return
  }
  row.saving = true
  try {
    const scopeType = row.scope_type === 'SHARED_POOL' ? 'SHARED_POOL' : 'LOCAL_FIELD'
    const payload: FieldPoolUpdate = {
      pool_name: poolName,
      pool_desc: row.pool_desc.trim(),
      synonyms: parseSynonyms(row.synonyms_text),
      data_type: row.role === 'METRIC' ? 'NUMBER' : row.role === 'TIME' ? 'DATE' : 'STRING',
      is_time_axis: row.role === 'TIME',
      additivity: row.additivity,
      masking_rule: row.masking_rule,
      column_comment: row.column_comment,
      scope_type: scopeType,
      owner_object_id: scopeType === 'LOCAL_FIELD' ? props.objectId : null,
    }
    const updated = await api.updatePool(row.pool_id, payload)
    row.pool_name = updated.pool_name
    row.pool_desc = updated.pool_desc || ''
    row.synonyms_text = (updated.synonyms || []).join(', ')
    row.additivity = updated.additivity || row.additivity
    row.masking_rule = updated.masking_rule || 'NONE'
    row.column_comment = updated.column_comment || row.column_comment
    row.scope_type = updated.scope_type || scopeType
    row.original_scope_type = row.scope_type
    row.dirty = false
    showToast(`语义字段「${row.pool_name}」已保存`)
    emit('changed')
  } catch (error) {
    showToast(
      `保存语义字段失败：${error instanceof Error ? error.message : String(error)}`,
      'error',
    )
  } finally {
    row.saving = false
  }
}

function closeStudio(): void {
  emit('close')
}

watch(
  () => [props.open, props.objectId] as const,
  ([open, objectId]) => {
    if (open && objectId) void loadFields(objectId)
    if (!open) {
      rows.value = []
      loadError.value = ''
    }
  },
)
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/30 p-4 backdrop-blur-sm"
      @click.self="closeStudio"
    >
      <div class="flex max-h-[88vh] w-full max-w-6xl flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl">
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div>
            <div class="flex flex-wrap items-center gap-2">
              <h3 class="text-base font-semibold text-slate-800">语义字段配置台</h3>
              <span class="rounded-md border border-blue-100 bg-blue-50 px-1.5 py-0.5 font-mono text-[11px] text-blue-600">
                {{ objectId }}
              </span>
              <span v-if="objectName" class="text-xs text-slate-500">{{ objectName }}</span>
            </div>
            <p class="mt-1 text-xs leading-relaxed text-slate-400">
              将 SQL 输出列导入为语义字段：维护中文业务名、同义词、业务口径说明、字段角色、默认聚合与脱敏规则；默认标注为“单表语义字段”，仅在多表共享同一概念时显式关联为跨表共享语义字段。
            </p>
          </div>
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 transition hover:border-slate-300 hover:text-slate-700"
            aria-label="关闭语义字段配置台"
            @click="closeStudio"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 bg-slate-50/60 px-5 py-2 text-[11px] text-slate-500">
          <span>共 {{ rows.length }} 个语义字段 · 跨表共享语义字段 {{ sharedCount }} 个</span>
          <span>物理列名与 SQL 强绑定，只读展示；修改业务语义后逐行保存即可热同步 cokeai。</span>
        </div>

        <div class="custom-scrollbar min-h-0 flex-1 overflow-auto p-4">
          <div v-if="loading" class="py-12 text-center text-xs text-slate-400">正在加载语义字段…</div>
          <div
            v-else-if="loadError"
            class="rounded-xl border border-rose-200 bg-rose-50 px-4 py-6 text-center text-xs text-rose-600"
          >
            {{ loadError }}
          </div>
          <div
            v-else-if="rows.length === 0"
            class="rounded-xl border border-dashed border-slate-200 bg-slate-50/50 px-4 py-12 text-center text-xs text-slate-400"
          >
            当前数据对象尚未导入语义字段，请先点击“一键导入语义字段并开始配置”。
          </div>
          <div v-else class="overflow-x-auto">
            <table class="min-w-[1120px] w-full text-xs">
              <thead class="bg-slate-50 text-[11px] text-slate-500">
                <tr>
                  <th class="whitespace-nowrap px-3 py-2 text-left font-medium">物理列（只读）</th>
                  <th class="min-w-[240px] px-3 py-2 text-left font-medium">业务语义</th>
                  <th class="min-w-[190px] px-3 py-2 text-left font-medium">同义词与口径说明</th>
                  <th class="whitespace-nowrap px-3 py-2 text-left font-medium">字段角色 / 默认聚合</th>
                  <th class="min-w-[140px] px-3 py-2 text-left font-medium">物理与安全</th>
                  <th class="min-w-[190px] px-3 py-2 text-left font-medium">跨表共享语义字段</th>
                  <th class="whitespace-nowrap px-3 py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                <tr v-for="row in rows" :key="row.pool_id" class="align-top hover:bg-slate-50/50">
                  <td class="px-3 py-3">
                    <code class="inline-block rounded-md bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                      {{ row.physical_col }}
                    </code>
                    <div class="mt-1.5 break-all font-mono text-[10px] text-slate-400">
                      {{ row.pool_id }}
                    </div>
                    <div v-if="row.column_comment" class="mt-1 text-[10px] leading-snug text-slate-400">
                      注释：{{ row.column_comment }}
                    </div>
                  </td>
                  <td class="px-3 py-3">
                    <input
                      v-model="row.pool_name"
                      type="text"
                      placeholder="中文业务名"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none focus:ring-2 focus:ring-blue-500/15"
                      @input="markDirty(row)"
                    />
                  </td>
                  <td class="space-y-1.5 px-3 py-3">
                    <input
                      v-model="row.synonyms_text"
                      type="text"
                      placeholder="同义词标签，用逗号分隔"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none focus:ring-2 focus:ring-blue-500/15"
                      @input="markDirty(row)"
                    />
                    <div class="flex flex-wrap gap-1">
                      <span
                        v-for="syn in parseSynonyms(row.synonyms_text).slice(0, 4)"
                        :key="syn"
                        class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] text-slate-500"
                      >
                        {{ syn }}
                      </span>
                    </div>
                    <input
                      v-model="row.pool_desc"
                      type="text"
                      placeholder="业务口径说明"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none focus:ring-2 focus:ring-blue-500/15"
                      @input="markDirty(row)"
                    />
                  </td>
                  <td class="space-y-1.5 px-3 py-3">
                    <select
                      v-model="row.role"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none"
                      @change="markDirty(row)"
                    >
                      <option v-for="opt in roleOptions" :key="opt.value" :value="opt.value">
                        {{ opt.label }}
                      </option>
                    </select>
                    <select
                      v-model="row.additivity"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none"
                      @change="markDirty(row)"
                    >
                      <option v-for="opt in additivityOptions" :key="opt.value" :value="opt.value">
                        {{ opt.label }}
                      </option>
                    </select>
                  </td>
                  <td class="px-3 py-3">
                    <select
                      v-model="row.masking_rule"
                      class="w-full rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs text-slate-700 focus:border-blue-400 focus:outline-none"
                      @change="markDirty(row)"
                    >
                      <option v-for="opt in maskingOptions" :key="opt.value" :value="opt.value">
                        {{ opt.label }}
                      </option>
                    </select>
                  </td>
                  <td class="px-3 py-3">
                    <span
                      class="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-medium"
                      :class="
                        row.scope_type === 'SHARED_POOL'
                          ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                          : 'border-slate-200 bg-slate-50 text-slate-600'
                      "
                    >
                      <Link2 v-if="row.scope_type === 'SHARED_POOL'" class="h-2.5 w-2.5" />
                      {{ row.scope_type === 'SHARED_POOL' ? '跨表共享语义字段' : '单表语义字段' }}
                    </span>
                    <label class="mt-2 flex items-center gap-1.5 text-[11px] text-slate-500">
                      <input
                        type="checkbox"
                        class="h-3.5 w-3.5 rounded border-slate-300 accent-blue-600"
                        :checked="row.scope_type === 'SHARED_POOL'"
                        @change="toggleShared(row, ($event.target as HTMLInputElement).checked)"
                      />
                      关联为跨表共享语义字段
                    </label>
                  </td>
                  <td class="whitespace-nowrap px-3 py-3 text-right">
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50"
                      :class="
                        row.dirty
                          ? 'bg-blue-600 text-white hover:bg-blue-700'
                          : 'border border-slate-200 bg-white text-slate-600 hover:border-blue-300 hover:text-blue-700'
                      "
                      :disabled="row.saving"
                      @click="saveRow(row)"
                    >
                      <Save v-if="!row.saving" class="h-3.5 w-3.5" />
                      <span v-if="row.saving">保存中…</span>
                      <span v-else>保存</span>
                    </button>
                    <div v-if="!row.dirty" class="mt-1 inline-flex items-center gap-0.5 text-[10px] text-emerald-600">
                      <Check class="h-2.5 w-2.5" /> 已同步
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 bg-slate-50/70 px-5 py-3 text-[11px] text-slate-400">
          <span>保存后会刷新血缘与 cokeai 召回快照；跨表共享语义字段仅在明确共享同一业务概念时开启。</span>
          <button
            type="button"
            class="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-600 transition hover:border-slate-300 hover:text-slate-800"
            @click="closeStudio"
          >
            完成
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
