<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import type { DataObjectOut, EdgeCreate, EdgeOut, EdgeUpdate, JoinKey } from '@/api/types'
import { showToast } from '@/composables/useToast'

const CARDINALITIES = ['1:1', '1:N', 'N:1', 'N:M'] as const

const CARDINALITY_LABELS: Record<string, string> = {
  '1:1': '一对一',
  '1:N': '一对多',
  'N:1': '多对一',
  'N:M': '多对多',
}

const JOIN_TYPE_LABELS: Record<string, string> = {
  LEFT: '左连接',
  INNER: '内连接',
}

const props = withDefaults(
  defineProps<{
    open: boolean
    mode?: 'create' | 'edit'
    edge?: EdgeOut | null
    leftObject?: DataObjectOut | null
    rightObject?: DataObjectOut | null
    leftColumns?: string[]
    rightColumns?: string[]
    saving?: boolean
    error?: string
  }>(),
  {
    mode: 'create',
    edge: null,
    leftObject: null,
    rightObject: null,
    leftColumns: () => [],
    rightColumns: () => [],
    saving: false,
    error: '',
  },
)

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'save', payload: EdgeCreate | EdgeUpdate): void
  (event: 'delete', edge: EdgeOut): void
}>()

const localError = ref('')
const advancedOpen = ref(false)
const form = reactive({
  cardinality: '1:1',
  join_type: 'LEFT',
  time_align_mode: 'NONE',
  relation_label: '',
  route_priority: 'NORMAL',
  description: '',
  join_keys: [{ left_field: '', right_field: '' }] as JoinKey[],
})

function resetForm(): void {
  localError.value = ''
  advancedOpen.value = false
  const edge = props.edge
  if (props.mode === 'edit' && edge) {
    form.cardinality = edge.cardinality || '1:1'
    form.join_type = String(edge.join_type || 'LEFT').toUpperCase().startsWith('INNER')
      ? 'INNER'
      : 'LEFT'
    form.time_align_mode = edge.time_align_mode || 'NONE'
    form.relation_label = edge.relation_label || ''
    form.route_priority = edge.route_priority || 'NORMAL'
    form.description = edge.description || ''
    const keys = Array.isArray(edge.join_keys) ? edge.join_keys : []
    form.join_keys = keys.length
      ? keys.map((key) => ({
          left_field: String(key.left_field || ''),
          right_field: String(key.right_field || ''),
        }))
      : [{ left_field: '', right_field: '' }]
    return
  }
  form.cardinality = '1:1'
  form.join_type = 'LEFT'
  form.time_align_mode = 'NONE'
  form.relation_label = ''
  form.route_priority = 'NORMAL'
  form.description = ''
  form.join_keys = [
    {
      left_field: props.leftColumns[0] || '',
      right_field: props.rightColumns[0] || '',
    },
  ]
}

watch(
  () => [props.open, props.mode, props.edge],
  () => {
    if (props.open) resetForm()
  },
  { immediate: true, deep: true },
)

watch(
  () => [props.leftColumns, props.rightColumns],
  () => {
    if (!props.open || props.mode !== 'create') return
    for (const key of form.join_keys) {
      if (!key.left_field && props.leftColumns.length) key.left_field = props.leftColumns[0]
      if (!key.right_field && props.rightColumns.length) key.right_field = props.rightColumns[0]
    }
  },
)

const sourceName = computed(() => props.leftObject?.obj_name || props.leftObject?.obj_id || '起点对象')
const targetName = computed(() => props.rightObject?.obj_name || props.rightObject?.obj_id || '终点对象')
const isManyToMany = computed(() => form.cardinality === 'N:M')
const labelLength = computed(() => form.relation_label.trim().length)

const previewJoinKeys = computed(() =>
  form.join_keys
    .filter((key) => key.left_field && key.right_field)
    .map((key) => `${key.left_field} = ${key.right_field}`),
)

const previewKeyFields = computed(() => {
  const labels: string[] = []
  for (const key of form.join_keys) {
    if (!key.left_field || !key.right_field) continue
    const label =
      key.left_field === key.right_field
        ? key.left_field
        : `${key.left_field}（${key.right_field}）`
    if (!labels.includes(label)) labels.push(label)
  }
  return labels
})

const previewHumanText = computed(() => {
  const cardinalityLabel = CARDINALITY_LABELS[form.cardinality] || form.cardinality
  const joinTypeLabel = JOIN_TYPE_LABELS[form.join_type] || JOIN_TYPE_LABELS.LEFT
  const relationLabel = form.relation_label.trim() || '关联关系'
  const fieldsText = previewKeyFields.value.length
    ? previewKeyFields.value.join('、')
    : '关联键'
  let text = `【${sourceName.value}】与【${targetName.value}】通过 ${fieldsText} 关联（${cardinalityLabel} · ${joinTypeLabel}，关系：${relationLabel}）`
  const tails: string[] = []
  if (isManyToMany.value) tails.push('明细先聚合防重复计算')
  if (form.time_align_mode === 'COMMON_WATERMARK') tails.push('公共交易日水位线对齐')
  if (tails.length) text += `；已自动启用${tails.join('与')}。`
  else text += '。'
  return text
})

function addJoinKey(): void {
  form.join_keys.push({
    left_field: props.leftColumns[0] || '',
    right_field: props.rightColumns[0] || '',
  })
}

function removeJoinKey(index: number): void {
  if (form.join_keys.length <= 1) return
  form.join_keys.splice(index, 1)
}

function validateForm(): string {
  const label = form.relation_label.trim()
  if (label.length < 4 || label.length > 15) {
    return '关系简述为必填项，长度需为 4～15 个字（例如：同日申赎流水）'
  }
  if (!CARDINALITIES.includes(form.cardinality as (typeof CARDINALITIES)[number])) {
    return '请选择合法的关系基数'
  }
  if (!['LEFT', 'INNER'].includes(form.join_type)) {
    return '请选择合法的连接方式'
  }
  if (!['NONE', 'COMMON_WATERMARK'].includes(form.time_align_mode)) {
    return '请选择时间对齐方式'
  }
  if (form.join_keys.length === 0) {
    return '至少配置一组关联键映射'
  }
  for (const key of form.join_keys) {
    if (!key.left_field || !key.right_field) {
      return '每一组关联键都必须同时选择左对象字段与右对象字段'
    }
  }
  return ''
}

function submit(): void {
  localError.value = ''
  const message = validateForm()
  if (message) {
    localError.value = message
    showToast(message, 'error')
    return
  }
  const joinKeys = form.join_keys.map((key) => ({
    left_field: key.left_field,
    right_field: key.right_field,
  }))
  if (props.mode === 'edit' && props.edge) {
    const payload: EdgeUpdate = {
      cardinality: form.cardinality,
      join_type: form.join_type,
      time_align_mode: form.time_align_mode,
      route_priority: form.route_priority,
      relation_label: form.relation_label.trim(),
      description: form.description.trim(),
      join_keys: joinKeys,
    }
    emit('save', payload)
    return
  }
  const payload: EdgeCreate = {
    left_obj_id: props.leftObject?.obj_id || '',
    right_obj_id: props.rightObject?.obj_id || '',
    cardinality: form.cardinality,
    join_type: form.join_type,
    time_align_mode: form.time_align_mode,
    route_priority: form.route_priority,
    relation_label: form.relation_label.trim(),
    description: form.description.trim(),
    join_keys: joinKeys,
  }
  emit('save', payload)
}

function requestDelete(): void {
  if (!props.edge) return
  if (
    !window.confirm(
      `确认删除关联关系「${sourceName.value} → ${targetName.value}」？删除后将自动刷新血缘。`,
    )
  ) {
    return
  }
  emit('delete', props.edge)
}
</script>

<template>
  <div
    v-if="props.open"
    class="fixed inset-0 z-50 flex justify-end bg-slate-900/30 backdrop-blur-[1px]"
    @click.self="emit('close')"
  >
    <aside class="fade-in flex h-full w-full max-w-[480px] flex-col bg-white shadow-2xl">
      <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
        <div>
          <h3 class="text-base font-semibold text-slate-900">
            {{ props.mode === 'edit' ? '编辑关联关系' : '配置关联关系' }}
          </h3>
          <div class="mt-2 flex flex-wrap items-center gap-1.5 text-xs text-slate-600">
            <span class="rounded-lg border border-blue-200 bg-blue-50 px-2 py-0.5 font-medium text-blue-700">
              {{ sourceName }}
            </span>
            <span class="font-mono text-slate-400">→</span>
            <span class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-0.5 font-medium text-slate-700">
              {{ targetName }}
            </span>
          </div>
          <p class="mt-1.5 text-[11px] text-slate-400">
            起点对象 → 终点对象，结构化配置将自动拼装进业务端《人话版取数说明书》。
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

      <div class="custom-scrollbar flex-1 space-y-4 overflow-y-auto px-5 py-4">
        <!-- 1. 关系基数 -->
        <div>
          <label class="mb-1.5 block text-xs font-medium text-slate-600">关系基数 *</label>
          <select
            v-model="form.cardinality"
            class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
          >
            <option v-for="item in CARDINALITIES" :key="item" :value="item">
              {{ item }}（{{ CARDINALITY_LABELS[item] }}）
            </option>
          </select>
        </div>

        <!-- 2. 连接方式 -->
        <div>
          <label class="mb-1.5 block text-xs font-medium text-slate-600">连接方式 *</label>
          <div class="grid grid-cols-2 gap-2">
            <button
              type="button"
              class="rounded-xl border px-3 py-2 text-left text-xs transition"
              :class="
                form.join_type === 'LEFT'
                  ? 'border-blue-400 bg-blue-50 text-blue-700 ring-1 ring-blue-200'
                  : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'
              "
              @click="form.join_type = 'LEFT'"
            >
              <div class="font-semibold">LEFT JOIN</div>
              <div class="mt-0.5 text-[11px] text-slate-400">默认 · 保留左表全部记录</div>
            </button>
            <button
              type="button"
              class="rounded-xl border px-3 py-2 text-left text-xs transition"
              :class="
                form.join_type === 'INNER'
                  ? 'border-blue-400 bg-blue-50 text-blue-700 ring-1 ring-blue-200'
                  : 'border-slate-200 bg-white text-slate-600 hover:border-slate-300'
              "
              @click="form.join_type = 'INNER'"
            >
              <div class="font-semibold">INNER JOIN</div>
              <div class="mt-0.5 text-[11px] text-slate-400">仅保留两端均匹配记录</div>
            </button>
          </div>
        </div>

        <!-- 3. 关联键映射 -->
        <div>
          <div class="mb-1.5 flex items-center justify-between">
            <label class="text-xs font-medium text-slate-600">关联键映射 *</label>
            <button
              type="button"
              class="rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1 text-xs font-medium text-blue-700 hover:bg-blue-100"
              @click="addJoinKey"
            >
              + 添加一组
            </button>
          </div>
          <div class="space-y-2">
            <div
              v-for="(key, idx) in form.join_keys"
              :key="idx"
              class="flex items-center gap-2"
            >
              <select
                v-model="key.left_field"
                class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="">选择起点字段</option>
                <option
                  v-if="key.left_field && !props.leftColumns.includes(key.left_field)"
                  :value="key.left_field"
                >
                  {{ key.left_field }}
                </option>
                <option v-for="col in props.leftColumns" :key="col" :value="col">
                  {{ col }}
                </option>
              </select>
              <span class="text-xs text-slate-400">=</span>
              <select
                v-model="key.right_field"
                class="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="">选择终点字段</option>
                <option
                  v-if="key.right_field && !props.rightColumns.includes(key.right_field)"
                  :value="key.right_field"
                >
                  {{ key.right_field }}
                </option>
                <option v-for="col in props.rightColumns" :key="col" :value="col">
                  {{ col }}
                </option>
              </select>
              <button
                type="button"
                class="shrink-0 text-xs text-rose-500 hover:text-rose-700 disabled:opacity-30"
                :disabled="form.join_keys.length <= 1"
                @click="removeJoinKey(idx)"
              >
                移除
              </button>
            </div>
          </div>
          <p class="mt-1.5 text-[11px] text-slate-400">
            下拉选项直接来自两端数据对象 Dry-Run 返回的物理列，支持复合键多组配对。
          </p>
        </div>

        <!-- 4. 时间对齐方式 -->
        <div>
          <label class="mb-1.5 block text-xs font-medium text-slate-600">时间对齐方式 *</label>
          <div class="space-y-2">
            <label
              class="flex cursor-pointer items-start gap-2 rounded-xl border px-3 py-2 text-xs transition"
              :class="
                form.time_align_mode === 'NONE'
                  ? 'border-blue-300 bg-blue-50/70'
                  : 'border-slate-200 bg-white hover:border-slate-300'
              "
            >
              <input v-model="form.time_align_mode" type="radio" value="NONE" class="mt-0.5" />
              <span>
                <span class="block font-medium text-slate-700">无需日期对齐（维表关联）</span>
                <span class="mt-0.5 block text-[11px] text-slate-400">
                  适用于产品主数据、规则维表等无时间轴对象
                </span>
              </span>
            </label>
            <label
              class="flex cursor-pointer items-start gap-2 rounded-xl border px-3 py-2 text-xs transition"
              :class="
                form.time_align_mode === 'COMMON_WATERMARK'
                  ? 'border-blue-300 bg-blue-50/70'
                  : 'border-slate-200 bg-white hover:border-slate-300'
              "
            >
              <input
                v-model="form.time_align_mode"
                type="radio"
                value="COMMON_WATERMARK"
                class="mt-0.5"
              />
              <span>
                <span class="block font-medium text-slate-700">按交易日对齐（自动取公共水位线）</span>
                <span class="mt-0.5 block text-[11px] text-slate-400">
                  自动取两端对象最新交易日的较小值作为公共水位线
                </span>
              </span>
            </label>
          </div>
        </div>

        <!-- 5. 关系简述 -->
        <div>
          <div class="mb-1.5 flex items-center justify-between">
            <label class="text-xs font-medium text-slate-600">关系简述 *</label>
            <span
              class="text-[11px]"
              :class="
                labelLength >= 4 && labelLength <= 15 ? 'text-slate-400' : 'text-rose-500'
              "
            >
              {{ labelLength }}/15（4～15 字）
            </span>
          </div>
          <input
            v-model="form.relation_label"
            maxlength="15"
            placeholder="例如：归属基金经理、同日申赎流水"
            class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
          />
        </div>

        <!-- 6. 防膨胀策略（只读自动派生） -->
        <div>
          <label class="mb-1.5 block text-xs font-medium text-slate-600">防膨胀策略</label>
          <div
            class="flex items-center gap-2 rounded-xl border px-3 py-2 text-xs"
            :class="
              isManyToMany
                ? 'border-violet-200 bg-violet-50 text-violet-700'
                : 'border-slate-200 bg-slate-50 text-slate-500'
            "
          >
            <span
              class="h-1.5 w-1.5 shrink-0 rounded-full"
              :class="isManyToMany ? 'bg-violet-500' : 'bg-slate-300'"
            />
            <span v-if="isManyToMany" class="font-medium">
              已开启：先聚合再关联防重复计算（由 N:M 基数自动派生）
            </span>
            <span v-else>未开启（仅 N:M 基数自动启用明细先聚合防膨胀）</span>
          </div>
        </div>

        <!-- 7. 路由优先级（高级折叠） -->
        <div class="rounded-xl border border-slate-200">
          <button
            type="button"
            class="flex w-full items-center justify-between px-3 py-2 text-xs font-medium text-slate-600"
            @click="advancedOpen = !advancedOpen"
          >
            <span>高级设置 · 路由优先级</span>
            <span class="text-slate-400">{{ advancedOpen ? '收起' : '展开' }}</span>
          </button>
          <div v-if="advancedOpen" class="space-y-3 border-t border-slate-100 px-3 py-3">
            <div class="grid grid-cols-2 gap-2">
              <button
                type="button"
                class="rounded-lg border px-3 py-2 text-left text-xs transition"
                :class="
                  form.route_priority === 'NORMAL'
                    ? 'border-blue-300 bg-blue-50 text-blue-700'
                    : 'border-slate-200 bg-white text-slate-600'
                "
                @click="form.route_priority = 'NORMAL'"
              >
                <div class="font-semibold">普通</div>
                <div class="mt-0.5 text-[11px] text-slate-400">默认路由代价</div>
              </button>
              <button
                type="button"
                class="rounded-lg border px-3 py-2 text-left text-xs transition"
                :class="
                  form.route_priority === 'PREFERRED'
                    ? 'border-blue-300 bg-blue-50 text-blue-700'
                    : 'border-slate-200 bg-white text-slate-600'
                "
                @click="form.route_priority = 'PREFERRED'"
              >
                <div class="font-semibold">优先路径</div>
                <div class="mt-0.5 text-[11px] text-slate-400">优先选择该关联路径</div>
              </button>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">业务说明（可选）</label>
              <input
                v-model="form.description"
                placeholder="补充该关联关系的业务背景说明"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-xs focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
          </div>
        </div>

        <!-- 业务端实时预览卡 -->
        <div class="rounded-2xl border border-violet-200 bg-violet-50/50 p-3.5">
          <div class="flex items-center gap-1.5 text-xs font-semibold text-violet-800">
            <span class="h-1.5 w-1.5 rounded-full bg-violet-500" />
            业务端《取数说明书》实时预览
          </div>
          <p class="mt-2 text-xs leading-relaxed text-slate-700">{{ previewHumanText }}</p>
          <div class="mt-2.5 flex flex-wrap gap-1.5">
            <span
              class="rounded-full border px-2 py-0.5 text-[11px] font-medium"
              :class="
                isManyToMany
                  ? 'border-violet-300 bg-white text-violet-700'
                  : 'border-slate-200 bg-white text-slate-600'
              "
            >
              {{ form.cardinality }} · {{ CARDINALITY_LABELS[form.cardinality] }}
            </span>
            <span class="rounded-full border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600">
              {{ form.join_type }} JOIN · {{ JOIN_TYPE_LABELS[form.join_type] }}
            </span>
            <span
              v-if="isManyToMany"
              class="rounded-full border border-orange-200 bg-orange-50 px-2 py-0.5 text-[11px] text-orange-700"
            >
              先聚合再关联
            </span>
            <span
              v-if="form.time_align_mode === 'COMMON_WATERMARK'"
              class="rounded-full border border-sky-200 bg-sky-50 px-2 py-0.5 text-[11px] text-sky-700"
            >
              公共交易日水位线对齐
            </span>
          </div>
          <div v-if="previewJoinKeys.length" class="mt-2 text-[11px] text-slate-500">
            关联键：
            <span class="font-mono text-slate-700">{{ previewJoinKeys.join(' AND ') }}</span>
          </div>
        </div>

        <div
          v-if="localError || props.error"
          class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
        >
          {{ localError || props.error }}
        </div>
      </div>

      <div class="flex items-center justify-between gap-2 border-t border-slate-100 px-5 py-3.5">
        <button
          v-if="props.mode === 'edit'"
          type="button"
          class="rounded-xl border border-rose-200 bg-white px-3 py-2 text-xs font-medium text-rose-600 hover:bg-rose-50 disabled:opacity-50"
          :disabled="props.saving"
          @click="requestDelete"
        >
          删除关联
        </button>
        <div v-else />
        <div class="flex gap-2">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="emit('close')"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="props.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="submit"
          >
            {{ props.saving ? '保存中…' : '保存关联关系' }}
          </button>
        </div>
      </div>
    </aside>
  </div>
</template>
