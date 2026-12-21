<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { Boxes, Plus, RefreshCw } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import EntityBindingModal from '@/components/EntityBindingModal.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  EntityBindingCreatePayload,
  EntityBindingView,
  EntityDatasourceBucket,
  EntityRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const entities = ref<EntityRecord[]>([])
const objects = ref<DataObjectOut[]>([])
const loading = ref(false)
const selectedId = ref('')

const modalOpen = ref(false)
const modalSaving = ref(false)
const modalError = ref('')
const editingBinding = ref<EntityBindingView | null>(null)

const selectedEntity = computed<EntityRecord | null>(() => {
  return entities.value.find((item) => item.entity_id === selectedId.value) || null
})

const totalBindings = computed(() =>
  entities.value.reduce((total, entity) => total + (entity.bindings?.length || 0), 0),
)

interface RoleSection {
  key: string
  label: string
  hint: string
  items: EntityBindingView[]
  badgeClass: string
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function dialectCode(dialect?: string | null): string {
  const normalized = String(dialect || 'postgres').toLowerCase()
  if (normalized === 'clickhouse' || normalized === 'ch') return 'ClickHouse'
  if (normalized === 'mysql' || normalized === 'mariadb') return 'MySQL'
  return 'PostgreSQL'
}

function dialectBadgeClass(dialect?: string | null): string {
  const code = dialectCode(dialect)
  if (code === 'ClickHouse') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (code === 'MySQL') return 'border-sky-200 bg-sky-50 text-sky-700'
  return 'border-cyan-200 bg-cyan-50 text-cyan-700'
}

function healthLabel(status?: string | null): string {
  const normalized = String(status || 'UNKNOWN').toUpperCase()
  if (normalized === 'HEALTHY') return '健康'
  if (normalized === 'BROKEN') return '异常'
  if (normalized === 'DEGRADED') return '降级'
  if (normalized === 'UNKNOWN') return '未巡检'
  return status || '未知'
}

function healthClass(status?: string | null): string {
  const normalized = String(status || 'UNKNOWN').toUpperCase()
  if (normalized === 'HEALTHY') return 'bg-emerald-50 text-emerald-700'
  if (normalized === 'BROKEN') return 'bg-rose-50 text-rose-700'
  if (normalized === 'DEGRADED') return 'bg-amber-50 text-amber-700'
  return 'bg-slate-100 text-slate-500'
}

function roleSections(bucket: EntityDatasourceBucket): RoleSection[] {
  return [
    {
      key: 'ANCHOR',
      label: 'ANCHOR 主表',
      hint: '同实体同源唯一主属性表',
      items: bucket.anchor || [],
      badgeClass: 'border-blue-200 bg-blue-50 text-blue-700',
    },
    {
      key: 'SNAPSHOT',
      label: 'SNAPSHOT 快照',
      hint: '时序快照 / 明细事实表',
      items: bucket.snapshots || [],
      badgeClass: 'border-slate-200 bg-slate-100 text-slate-600',
    },
    {
      key: 'WIDE_COPY',
      label: 'WIDE_COPY 宽表',
      hint: '同源宽表副本',
      items: bucket.wide_copies || [],
      badgeClass: 'border-violet-200 bg-violet-50 text-violet-700',
    },
  ]
}

async function loadAll(keepSelection = true): Promise<void> {
  loading.value = true
  try {
    const [entityData, objectData] = await Promise.all([
      api.listAssetEntities(),
      api.listObjects(),
    ])
    entities.value = entityData
    objects.value = objectData
    if (
      !keepSelection ||
      !selectedId.value ||
      !entityData.some((item) => item.entity_id === selectedId.value)
    ) {
      selectedId.value =
        entityData.find((item) => item.entity_id === 'ent_product')?.entity_id ||
        entityData[0]?.entity_id ||
        ''
    }
  } catch (error) {
    showToast(`加载业务实体失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function selectEntity(entityId: string): void {
  selectedId.value = entityId
}

function openCreateBinding(): void {
  editingBinding.value = null
  modalError.value = ''
  modalOpen.value = true
}

function openEditBinding(binding: EntityBindingView): void {
  editingBinding.value = binding
  modalError.value = ''
  modalOpen.value = true
}

function closeBindingModal(): void {
  if (modalSaving.value) return
  modalOpen.value = false
  editingBinding.value = null
  modalError.value = ''
}

async function submitBinding(payload: EntityBindingCreatePayload): Promise<void> {
  if (!selectedEntity.value || modalSaving.value) return
  modalSaving.value = true
  modalError.value = ''
  const entityId = selectedEntity.value.entity_id
  try {
    if (editingBinding.value) {
      await api.updateEntityBinding(entityId, editingBinding.value.binding_id, {
        binding_role: payload.binding_role,
        business_key_col: payload.business_key_col,
        grain_cols: payload.grain_cols,
      })
      showToast(`已调整 ${payload.object_id} 的挂载配置`)
    } else {
      await api.createEntityBinding(entityId, payload)
      showToast(`已挂载物理对象 ${payload.object_id}`)
    }
    modalOpen.value = false
    editingBinding.value = null
    await loadAll()
  } catch (error) {
    modalError.value = errorMessage(error)
  } finally {
    modalSaving.value = false
  }
}

async function unbindObject(binding: EntityBindingView): Promise<void> {
  if (!selectedEntity.value) return
  const label = binding.object_name || binding.object_id
  if (!window.confirm(`确认将物理对象「${label}」从实体「${selectedEntity.value.entity_name}」解绑？`)) {
    return
  }
  try {
    await api.deleteEntityBinding(selectedEntity.value.entity_id, binding.binding_id)
    showToast(`已解绑物理对象 ${binding.object_id}`)
    await loadAll()
  } catch (error) {
    showToast(`解绑失败：${errorMessage(error)}`, 'error')
  }
}

onMounted(() => {
  if (props.active) void loadAll(false)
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
      title="业务实体管理"
      description="纯业务语义层的实体本体：同一实体在同一物理数据源下仅允许 1 张 ANCHOR 主表，其余挂载为 SNAPSHOT 快照或 WIDE_COPY 宽表副本，并按数据源严格分桶隔离。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        实体 <span class="font-semibold text-slate-900">{{ entities.length }}</span>
      </span>
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        物理挂载 <span class="font-semibold text-slate-900">{{ totalBindings }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="loadAll()"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新实体
      </button>
    </PageHeader>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-[290px_minmax(0,1fr)]">
      <!-- 实体卡片列表 -->
      <div class="space-y-2">
        <div
          v-for="entity in entities"
          :key="entity.entity_id"
          role="button"
          tabindex="0"
          class="cursor-pointer rounded-2xl border bg-white p-3.5 shadow-sm transition"
          :class="
            selectedId === entity.entity_id
              ? 'border-blue-300 ring-2 ring-blue-100'
              : 'border-slate-200 hover:border-blue-200'
          "
          @click="selectEntity(entity.entity_id)"
          @keydown.enter="selectEntity(entity.entity_id)"
        >
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span
                  class="rounded-full border px-1.5 py-0.5 text-[10px] font-semibold"
                  :class="
                    entity.entity_type === 'EVENT'
                      ? 'border-violet-200 bg-violet-50 text-violet-700'
                      : 'border-blue-200 bg-blue-50 text-blue-700'
                  "
                >
                  {{ entity.entity_type === 'EVENT' ? '事件' : '主数据' }}
                </span>
                <span class="truncate text-sm font-semibold text-slate-800">
                  {{ entity.entity_name }}
                </span>
              </div>
              <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ entity.entity_id }}</div>
            </div>
            <span class="shrink-0 rounded-full bg-slate-100 px-2 py-0.5 text-[10px] text-slate-500">
              {{ entity.bindings?.length || 0 }} 挂载
            </span>
          </div>
          <div class="mt-2 space-y-0.5 text-[11px] text-slate-500">
            <div>
              唯一业务键
              <span class="font-medium text-slate-700">{{ entity.business_key_name }}</span>
              <span class="ml-1 font-mono text-slate-400">{{ entity.business_key_type }}</span>
            </div>
            <div v-if="entity.display_field_name">展示字段：{{ entity.display_field_name }}</div>
            <div v-if="entity.domain_id">所属业务域：{{ entity.domain_id }}</div>
          </div>
          <div v-if="entity.description" class="mt-1.5 line-clamp-2 text-[11px] leading-relaxed text-slate-400">
            {{ entity.description }}
          </div>
        </div>

        <div
          v-if="loading && entities.length === 0"
          class="rounded-2xl border border-slate-200 bg-white px-4 py-10 text-center text-xs text-slate-400"
        >
          正在加载业务实体…
        </div>
        <div
          v-else-if="entities.length === 0"
          class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-10 text-center text-xs text-slate-400"
        >
          暂无业务实体
        </div>
      </div>

      <!-- 选中实体详情：按数据源分桶 1:N 挂载 -->
      <div v-if="selectedEntity" class="space-y-3">
        <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <Boxes class="h-4 w-4 text-blue-600" />
                <h2 class="text-base font-semibold text-slate-900">
                  {{ selectedEntity.entity_name }}
                </h2>
                <span class="font-mono text-[11px] text-blue-600">{{ selectedEntity.entity_id }}</span>
                <span
                  class="rounded-full border px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    selectedEntity.entity_type === 'EVENT'
                      ? 'border-violet-200 bg-violet-50 text-violet-700'
                      : 'border-blue-200 bg-blue-50 text-blue-700'
                  "
                >
                  {{ selectedEntity.entity_type === 'EVENT' ? '事件实体' : '主数据实体' }}
                </span>
              </div>
              <p v-if="selectedEntity.description" class="mt-1 text-xs leading-relaxed text-slate-500">
                {{ selectedEntity.description }}
              </p>
              <div class="mt-2 flex flex-wrap gap-2 text-[11px] text-slate-500">
                <span class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1">
                  业务键：<span class="font-medium text-slate-700">{{ selectedEntity.business_key_name }}</span>
                  <span class="ml-1 font-mono text-slate-400">{{ selectedEntity.business_key_type }}</span>
                </span>
                <span v-if="selectedEntity.display_field_name" class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1">
                  展示字段：{{ selectedEntity.display_field_name }}
                </span>
                <span v-if="selectedEntity.domain_id" class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1">
                  业务域：{{ selectedEntity.domain_id }}
                </span>
              </div>
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
              @click="openCreateBinding"
            >
              <Plus class="h-3.5 w-3.5" />
              新增物理对象绑定
            </button>
          </div>
        </div>

        <div
          v-if="!selectedEntity.datasource_buckets || selectedEntity.datasource_buckets.length === 0"
          class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-10 text-center"
        >
          <div class="text-sm font-medium text-slate-600">尚未挂载任何物理数据对象</div>
          <div class="mt-1 text-xs text-slate-400">
            点击「新增物理对象绑定」，按数据源分桶挂载 ANCHOR 主表 / SNAPSHOT 快照
          </div>
          <button
            type="button"
            class="mt-3 inline-flex items-center gap-1.5 rounded-xl border border-blue-200 bg-blue-50 px-3 py-1.5 text-xs font-medium text-blue-700 hover:bg-blue-100"
            @click="openCreateBinding"
          >
            <Plus class="h-3.5 w-3.5" />
            新增物理对象绑定
          </button>
        </div>

        <div
          v-for="bucket in selectedEntity.datasource_buckets || []"
          :key="bucket.datasource_id"
          class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
        >
          <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-sm font-semibold text-slate-800">
                {{ bucket.ds_name || bucket.datasource_id }}
              </span>
              <span class="font-mono text-[11px] text-slate-400">{{ bucket.datasource_id }}</span>
              <span
                class="rounded-full border px-2 py-0.5 text-[11px] font-medium"
                :class="dialectBadgeClass(bucket.dialect)"
              >
                {{ dialectCode(bucket.dialect) }}
              </span>
            </div>
            <span class="text-[11px] text-slate-400">
              ANCHOR {{ bucket.anchor?.length || 0 }} · SNAPSHOT {{ bucket.snapshots?.length || 0 }} ·
              WIDE_COPY {{ bucket.wide_copies?.length || 0 }}
            </span>
          </div>

          <div class="space-y-3 p-4">
            <template v-for="section in roleSections(bucket)" :key="`${bucket.datasource_id}-${section.key}`">
              <div v-if="section.items.length > 0" class="space-y-2">
                <div class="flex flex-wrap items-center gap-2">
                  <span
                    class="rounded-full border px-2 py-0.5 text-[11px] font-semibold"
                    :class="section.badgeClass"
                  >
                    {{ section.label }}
                  </span>
                  <span class="text-[11px] text-slate-400">{{ section.hint }}</span>
                </div>

                <div
                  v-for="binding in section.items"
                  :key="binding.binding_id"
                  class="rounded-xl border px-3 py-2.5 transition"
                  :class="
                    section.key === 'ANCHOR'
                      ? 'border-blue-100 bg-blue-50/40'
                      : 'border-slate-200 bg-white'
                  "
                >
                  <div class="flex flex-wrap items-start justify-between gap-2">
                    <div class="min-w-0">
                      <div class="flex flex-wrap items-center gap-2">
                        <span class="text-sm font-medium text-slate-800">
                          {{ binding.object_name || binding.object_id }}
                        </span>
                        <span class="font-mono text-[11px] text-blue-600">
                          {{ binding.object_id }}
                        </span>
                        <span
                          class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                          :class="healthClass(binding.health_status)"
                        >
                          {{ healthLabel(binding.health_status) }}
                        </span>
                      </div>
                      <div class="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
                        <span>
                          业务键列
                          <code class="ml-1 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-slate-700">
                            {{ binding.business_key_col }}
                          </code>
                        </span>
                        <span>数据源：<span class="font-mono">{{ binding.datasource_id }}</span></span>
                        <span v-if="binding.grain_cols && binding.grain_cols.length">
                          粒度列：<span class="font-mono">{{ binding.grain_cols.join(' / ') }}</span>
                        </span>
                      </div>
                    </div>
                    <div class="flex shrink-0 items-center gap-2">
                      <button
                        type="button"
                        class="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:border-blue-300 hover:text-blue-700"
                        @click="openEditBinding(binding)"
                      >
                        调整角色
                      </button>
                      <button
                        type="button"
                        class="rounded-lg border border-rose-200 bg-white px-2.5 py-1 text-xs font-medium text-rose-600 transition hover:bg-rose-50"
                        @click="unbindObject(binding)"
                      >
                        解绑
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </template>
          </div>
        </div>
      </div>

      <div
        v-else
        class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-12 text-center text-sm text-slate-400"
      >
        请选择左侧业务实体查看 1:N 物理对象挂载
      </div>
    </div>

    <EntityBindingModal
      :open="modalOpen"
      :entity="selectedEntity"
      :objects="objects"
      :binding="editingBinding"
      :saving="modalSaving"
      :error="modalError"
      @close="closeBindingModal"
      @submit="submitBinding"
    />
  </section>
</template>
