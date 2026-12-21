<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { AlertTriangle, CheckCircle2, X } from 'lucide-vue-next'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  EntityBindingCreatePayload,
  EntityBindingView,
  EntityRecord,
} from '@/api/types'

const props = withDefaults(
  defineProps<{
    open: boolean
    entity: EntityRecord | null
    objects: DataObjectOut[]
    binding?: EntityBindingView | null
    saving?: boolean
    error?: string
  }>(),
  {
    binding: null,
    saving: false,
    error: '',
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'submit', payload: EntityBindingCreatePayload): void
}>()

const ROLE_OPTIONS = [
  { value: 'ANCHOR', label: 'ANCHOR 主表（同实体同数据源唯一）' },
  { value: 'SNAPSHOT', label: 'SNAPSHOT 时序快照' },
  { value: 'WIDE_COPY', label: 'WIDE_COPY 同源宽表副本' },
]

const form = reactive({
  object_id: '',
  binding_role: 'SNAPSHOT',
  business_key_col: '',
  grain_cols_text: '',
})

const localError = ref('')
const columnsLoading = ref(false)
const objectColumns = ref<string[]>([])
const loadedObjectId = ref('')

const isEdit = computed(() => Boolean(props.binding))

const selectedObject = computed<DataObjectOut | null>(() => {
  return props.objects.find((obj) => obj.obj_id === form.object_id) || null
})

const selectedDatasourceId = computed(
  () => selectedObject.value?.datasource_id || 'ds_default_pg',
)

const existingAnchor = computed<EntityBindingView | null>(() => {
  if (!props.entity) return null
  const buckets = props.entity.datasource_buckets || []
  for (const bucket of buckets) {
    if (bucket.datasource_id !== selectedDatasourceId.value) continue
    const anchor = (bucket.anchor || [])[0]
    if (!anchor) return null
    if (props.binding && anchor.binding_id === props.binding.binding_id) return null
    return anchor
  }
  return null
})

const anchorConflict = computed(
  () =>
    form.binding_role === 'ANCHOR' &&
    Boolean(existingAnchor.value) &&
    existingAnchor.value?.object_id !== form.object_id,
)

const keyColumnMissing = computed(
  () =>
    Boolean(form.business_key_col.trim()) &&
    objectColumns.value.length > 0 &&
    !objectColumns.value.some(
      (col) => col.toLowerCase() === form.business_key_col.trim().toLowerCase(),
    ),
)

const selectedObjectChanged = computed(
  () => loadedObjectId.value !== form.object_id,
)

function resetForm(): void {
  localError.value = ''
  objectColumns.value = []
  loadedObjectId.value = ''
  if (props.binding) {
    form.object_id = props.binding.object_id
    form.binding_role = props.binding.binding_role || 'SNAPSHOT'
    form.business_key_col = props.binding.business_key_col || ''
    form.grain_cols_text = (props.binding.grain_cols || []).join(', ')
  } else {
    form.object_id = ''
    form.binding_role = 'SNAPSHOT'
    form.business_key_col = ''
    form.grain_cols_text = ''
  }
}

async function loadColumnsForObject(objectId: string): Promise<void> {
  if (!objectId) {
    objectColumns.value = []
    loadedObjectId.value = ''
    return
  }
  const obj = props.objects.find((item) => item.obj_id === objectId)
  if (!obj) return
  columnsLoading.value = true
  localError.value = ''
  try {
    const result = await api.dryRunObject(
      obj.sql_template,
      obj.datasource_id || 'ds_default_pg',
    )
    objectColumns.value = result.valid && Array.isArray(result.columns) ? result.columns : []
  } catch {
    objectColumns.value = []
  } finally {
    loadedObjectId.value = objectId
    columnsLoading.value = false
  }
}

watch(
  () => [props.open, props.binding, props.entity?.entity_id],
  () => {
    if (props.open) resetForm()
  },
  { immediate: true },
)

watch(
  () => [props.open, form.object_id],
  () => {
    if (!props.open) return
    const objectId = form.object_id
    if (!objectId) {
      objectColumns.value = []
      loadedObjectId.value = ''
      return
    }
    if (loadedObjectId.value === objectId) return
    void loadColumnsForObject(objectId)
  },
)

function handleObjectChange(): void {
  localError.value = ''
  if (!isEdit.value) {
    form.business_key_col = ''
    form.grain_cols_text = ''
  }
}

function closeModal(): void {
  emit('close')
}

function submitForm(): void {
  localError.value = ''
  if (!form.object_id) {
    localError.value = '请选择要挂载的物理数据对象'
    return
  }
  const keyCol = form.business_key_col.trim()
  if (!keyCol) {
    localError.value = '业务键列不能为空'
    return
  }
  if (!props.entity) {
    localError.value = '尚未选择业务实体'
    return
  }
  const grainCols = form.grain_cols_text
    .split(/[,，\n]/)
    .map((item) => item.trim())
    .filter(Boolean)
  const payload: EntityBindingCreatePayload = {
    object_id: form.object_id,
    binding_role: form.binding_role,
    business_key_col: keyCol,
    grain_cols: grainCols,
  }
  emit('submit', payload)
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 backdrop-blur-sm"
      @click.self="closeModal"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-start justify-between gap-3 border-b border-slate-100 px-5 py-4">
          <div>
            <h3 class="text-base font-semibold text-slate-900">
              {{ isEdit ? '调整物理对象挂载' : '挂载物理数据对象' }}
            </h3>
            <p class="mt-1 text-xs leading-relaxed text-slate-500">
              实体「{{ entity?.entity_name || entity?.entity_id }}」· 唯一业务键
              <span class="font-medium text-slate-700">{{ entity?.business_key_name }}</span>
              （{{ entity?.business_key_type || 'STRING' }}）
            </p>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            aria-label="关闭挂载弹窗"
            @click="closeModal"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                物理数据对象 *
              </label>
              <select
                v-model="form.object_id"
                :disabled="isEdit"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20 disabled:bg-slate-100 disabled:text-slate-500"
                @change="handleObjectChange"
              >
                <option value="">请选择物理数据对象</option>
                <option
                  v-for="obj in objects"
                  :key="obj.obj_id"
                  :value="obj.obj_id"
                >
                  {{ obj.obj_name }}（{{ obj.obj_id }} / {{ obj.datasource_id || 'ds_default_pg' }}）
                </option>
              </select>
              <div v-if="selectedObject" class="mt-1.5 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
                <span class="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono">
                  {{ selectedDatasourceId }}
                </span>
                <span>物理表：{{ selectedObject.table_name || '-' }}</span>
                <span>粒度：{{ selectedObject.grain || 'UNKNOWN' }}</span>
              </div>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                绑定角色 *
              </label>
              <select
                v-model="form.binding_role"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              >
                <option
                  v-for="role in ROLE_OPTIONS"
                  :key="role.value"
                  :value="role.value"
                >
                  {{ role.label }}
                </option>
              </select>
            </div>

            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">
                业务键列 *
              </label>
              <input
                v-model="form.business_key_col"
                :list="`entity-binding-cols-${entity?.entity_id || 'x'}`"
                type="text"
                placeholder="例如 prod_code"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
              <datalist :id="`entity-binding-cols-${entity?.entity_id || 'x'}`">
                <option v-for="col in objectColumns" :key="col" :value="col" />
              </datalist>
              <div class="mt-1 text-[11px] text-slate-500">
                <span v-if="columnsLoading">正在读取对象输出列…</span>
                <span v-else-if="selectedObjectChanged && form.object_id">
                  请先选择对象以加载物理列
                </span>
                <span v-else-if="objectColumns.length">
                  对象输出列：{{ objectColumns.join(' / ') }}
                </span>
                <span v-else-if="form.object_id">未能读取输出列，提交时由后端强校验</span>
                <span v-else>选择物理对象后可查看输出列并选择业务键列</span>
              </div>
            </div>

            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                粒度列（逗号分隔，可留空）
              </label>
              <input
                v-model="form.grain_cols_text"
                type="text"
                placeholder="例如 trade_date, exec_id"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-700 focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/20"
              />
            </div>
          </div>

          <!-- 1:N 防呆即时提示 -->
          <div class="rounded-xl border border-slate-200 bg-slate-50/80 p-3 text-xs">
            <div class="flex items-center gap-1.5 font-medium text-slate-700">
              <CheckCircle2 class="h-3.5 w-3.5 text-emerald-600" />
              1:N 实体挂载防呆规则（前端即时提示 + 后端强校验）
            </div>
            <ul class="mt-1.5 space-y-1 text-[11px] leading-relaxed text-slate-500">
              <li>1. 同一业务实体在同一物理数据源下最多只能绑定 1 张 ANCHOR 主属性表；</li>
              <li>2. 任何挂载对象必须包含该实体的唯一业务键列，且物理类型兼容，否则后端返回 400；</li>
              <li>3. 物理挂载按数据源严格分桶隔离，粒度裂变表应建为独立事件实体。</li>
            </ul>
            <div
              v-if="anchorConflict"
              class="mt-2 flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-2 text-[11px] text-amber-800"
            >
              <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                数据源 <span class="font-mono">{{ selectedDatasourceId }}</span> 下已存在
                ANCHOR 主表
                <span class="font-mono">{{ existingAnchor?.object_id }}</span>，
                同一实体同源仅允许一个 ANCHOR，请改选 SNAPSHOT / WIDE_COPY。
              </span>
            </div>
            <div
              v-if="keyColumnMissing"
              class="mt-2 flex items-start gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-2 text-[11px] text-rose-700"
            >
              <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                业务键列 <span class="font-mono">{{ form.business_key_col }}</span>
                不在该对象输出列中，提交将被后端 400 拦截。
              </span>
            </div>
          </div>

          <div
            v-if="localError || error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ localError || error }}
          </div>
        </div>

        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            type="button"
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="closeModal"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            @click="submitForm"
          >
            {{ saving ? '提交校验中…' : isEdit ? '保存调整' : '确认挂载' }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
