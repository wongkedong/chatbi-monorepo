<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Boxes, Layers, Plus, RefreshCw } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import EntityBindingModal from '@/components/EntityBindingModal.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  DomainOut,
  EntityBindingCreatePayload,
  EntityBindingView,
  EntityCreatePayload,
  EntityDatasourceBucket,
  EntityRecord,
  EntityUpdatePayload,
  FieldGroupCreate,
  FieldGroupRecord,
  FieldGroupUpdate,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

const entities = ref<EntityRecord[]>([])
const objects = ref<DataObjectOut[]>([])
const domains = ref<DomainOut[]>([])
const loading = ref(false)
const selectedId = ref('')
const detailTab = ref<'bindings' | 'groups'>('bindings')
const entityActionError = ref('')

const modalOpen = ref(false)
const modalSaving = ref(false)
const modalError = ref('')
const editingBinding = ref<EntityBindingView | null>(null)

const entityModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    entity_id: '',
    entity_name: '',
    entity_type: 'MASTER',
    domain_id: '',
    business_key_name: '',
    business_key_type: 'STRING',
    display_field_name: '',
    description: '',
    is_active: true,
  },
})

const groups = ref<FieldGroupRecord[]>([])
const groupsLoading = ref(false)

const groupModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    group_id: '',
    group_name: '',
    sort_order: 1,
    description: '',
    trigger_keywords_text: '',
  },
})

const selectedEntity = computed<EntityRecord | null>(() => {
  return entities.value.find((item) => item.entity_id === selectedId.value) || null
})

const selectedDomainName = computed(() => {
  const domainId = selectedEntity.value?.domain_id || ''
  if (!domainId) return ''
  return domains.value.find((item) => item.domain_id === domainId)?.domain_name || domainId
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

async function loadGroups(entityId: string): Promise<void> {
  if (!entityId) {
    groups.value = []
    return
  }
  groupsLoading.value = true
  try {
    groups.value = await api.listEntityFieldGroups(entityId)
  } catch (error) {
    groups.value = []
    showToast(`加载字段分组失败：${errorMessage(error)}`, 'error')
  } finally {
    groupsLoading.value = false
  }
}

async function loadAll(keepSelection = true): Promise<void> {
  loading.value = true
  entityActionError.value = ''
  try {
    const [entityData, objectData, domainData] = await Promise.all([
      api.listAssetEntities(true),
      api.listObjects(),
      api.listDomains(),
    ])
    entities.value = entityData
    objects.value = objectData
    domains.value = domainData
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
    if (selectedId.value) await loadGroups(selectedId.value)
  } catch (error) {
    showToast(`加载业务实体失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function selectEntity(entityId: string): void {
  selectedId.value = entityId
  void loadGroups(entityId)
}

/* ----------------------------- 业务实体完整 CRUD ----------------------------- */

function openEntityModal(entity?: EntityRecord): void {
  entityModal.error = ''
  if (entity) {
    entityModal.mode = 'edit'
    entityModal.form.entity_id = entity.entity_id
    entityModal.form.entity_name = entity.entity_name
    entityModal.form.entity_type = entity.entity_type || 'MASTER'
    entityModal.form.domain_id = entity.domain_id || ''
    entityModal.form.business_key_name = entity.business_key_name || ''
    entityModal.form.business_key_type = entity.business_key_type || 'STRING'
    entityModal.form.display_field_name = entity.display_field_name || ''
    entityModal.form.description = entity.description || ''
    entityModal.form.is_active = entity.is_active !== false
  } else {
    entityModal.mode = 'create'
    entityModal.form.entity_id = ''
    entityModal.form.entity_name = ''
    entityModal.form.entity_type = 'MASTER'
    entityModal.form.domain_id = domains.value[0]?.domain_id || 'dom_product'
    entityModal.form.business_key_name = ''
    entityModal.form.business_key_type = 'STRING'
    entityModal.form.display_field_name = ''
    entityModal.form.description = ''
    entityModal.form.is_active = true
  }
  entityModal.open = true
}

async function saveEntity(): Promise<void> {
  if (entityModal.saving) return
  entityModal.error = ''
  entityModal.saving = true
  try {
    const form = entityModal.form
    const entityId = form.entity_id.trim()
    const entityName = form.entity_name.trim()
    const keyName = form.business_key_name.trim()
    if (!entityId) throw new Error('实体编码（entity_id）不能为空')
    if (!entityName) throw new Error('实体名称不能为空')
    if (!keyName) throw new Error('唯一业务键名称不能为空')
    const description = form.description.trim()
    const displayField = form.display_field_name.trim() || null
    const domainId = form.domain_id.trim() || null
    if (entityModal.mode === 'create') {
      const payload: EntityCreatePayload = {
        entity_id: entityId,
        entity_name: entityName,
        entity_type: form.entity_type,
        business_key_name: keyName,
        business_key_type: form.business_key_type,
        display_field_name: displayField,
        domain_id: domainId,
        description,
        is_active: form.is_active,
      }
      await api.createAssetEntity(payload)
      showToast(`业务实体「${entityName}」已创建`)
      selectedId.value = entityId
    } else {
      const payload: EntityUpdatePayload = {
        entity_name: entityName,
        entity_type: form.entity_type,
        business_key_name: keyName,
        business_key_type: form.business_key_type,
        display_field_name: displayField,
        domain_id: domainId,
        description,
        is_active: form.is_active,
      }
      await api.updateAssetEntity(entityId, payload)
      showToast(`业务实体「${entityName}」已更新`)
    }
    entityModal.open = false
    await loadAll(true)
  } catch (error) {
    entityModal.error = errorMessage(error)
  } finally {
    entityModal.saving = false
  }
}

async function deleteEntity(entity: EntityRecord): Promise<void> {
  if (
    !window.confirm(
      `确认删除业务实体「${entity.entity_name}」？若仍存在关联的实体关系或语义字段将被拒绝并列出引用项。`,
    )
  ) {
    return
  }
  entityActionError.value = ''
  try {
    await api.deleteAssetEntity(entity.entity_id)
    showToast(`业务实体「${entity.entity_name}」已删除`)
    selectedId.value = ''
    await loadAll(false)
  } catch (error) {
    const message = errorMessage(error)
    entityActionError.value = `删除被拦截：${message}`
    showToast(`删除被拦截：${message}`, 'error')
  }
}

/* ----------------------------- 字段分组（业务主题面） ----------------------------- */

function parseKeywords(text: string): string[] {
  return Array.from(
    new Set(
      text
        .split(/[,，\n]/)
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  )
}

function openGroupModal(group?: FieldGroupRecord): void {
  groupModal.error = ''
  if (!selectedEntity.value) return
  if (group) {
    groupModal.mode = 'edit'
    groupModal.form.group_id = group.group_id
    groupModal.form.group_name = group.group_name
    groupModal.form.sort_order = group.sort_order || 0
    groupModal.form.description = group.description || ''
    groupModal.form.trigger_keywords_text = (group.trigger_keywords || []).join(', ')
  } else {
    groupModal.mode = 'create'
    groupModal.form.group_id = ''
    groupModal.form.group_name = ''
    groupModal.form.sort_order = groups.value.length + 1
    groupModal.form.description = ''
    groupModal.form.trigger_keywords_text = ''
  }
  groupModal.open = true
}

async function saveGroup(): Promise<void> {
  if (groupModal.saving || !selectedEntity.value) return
  groupModal.error = ''
  groupModal.saving = true
  try {
    const entityId = selectedEntity.value.entity_id
    const groupName = groupModal.form.group_name.trim()
    if (!groupName) throw new Error('分组名称不能为空')
    const sortOrder = Number(groupModal.form.sort_order)
    if (!Number.isFinite(sortOrder)) throw new Error('排序号必须为整数')
    const keywords = parseKeywords(groupModal.form.trigger_keywords_text)
    if (groupModal.mode === 'create') {
      const payload: FieldGroupCreate = {
        group_id: groupModal.form.group_id.trim() || null,
        group_name: groupName,
        sort_order: sortOrder,
        description: groupModal.form.description.trim(),
        trigger_keywords: keywords,
      }
      await api.createEntityFieldGroup(entityId, payload)
      showToast(`字段分组「${groupName}」已创建`)
    } else {
      const payload: FieldGroupUpdate = {
        group_name: groupName,
        sort_order: sortOrder,
        description: groupModal.form.description.trim(),
        trigger_keywords: keywords,
      }
      await api.updateEntityFieldGroup(entityId, groupModal.form.group_id, payload)
      showToast(`字段分组「${groupName}」已更新`)
    }
    groupModal.open = false
    await loadGroups(entityId)
  } catch (error) {
    groupModal.error = errorMessage(error)
  } finally {
    groupModal.saving = false
  }
}

async function deleteGroup(group: FieldGroupRecord): Promise<void> {
  if (!selectedEntity.value) return
  if (
    !window.confirm(
      `确认删除字段分组「${group.group_name}」？其下语义字段将保留并自动置为未分组，不会级联删除字段。`,
    )
  ) {
    return
  }
  try {
    await api.deleteEntityFieldGroup(selectedEntity.value.entity_id, group.group_id)
    showToast(`字段分组「${group.group_name}」已删除`)
    await loadGroups(selectedEntity.value.entity_id)
  } catch (error) {
    showToast(`删除字段分组失败：${errorMessage(error)}`, 'error')
  }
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
      description="以业务本体管理实体新建、编辑、字段分组与按数据源分桶的物理对象挂载，为语义字段归属、关系网图与问数路由提供统一实体底座。"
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
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openEntityModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新建业务实体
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

    <div
      v-if="entityActionError"
      class="flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700"
    >
      <span class="break-all">{{ entityActionError }}</span>
      <button type="button" class="shrink-0 font-medium text-rose-600 hover:underline" @click="entityActionError = ''">关闭提示</button>
    </div>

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
                  业务域：{{ selectedDomainName || selectedEntity.domain_id }}
                </span>
                <span
                  v-if="selectedEntity.is_active === false"
                  class="rounded-lg border border-slate-200 bg-slate-100 px-2 py-1 text-slate-500"
                >
                  已停用
                </span>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <button
                type="button"
                class="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
                @click="openEntityModal(selectedEntity)"
              >
                编辑实体
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1.5 rounded-xl border border-rose-200 bg-white px-3 py-2 text-xs font-medium text-rose-600 shadow-sm transition hover:bg-rose-50"
                @click="deleteEntity(selectedEntity)"
              >
                删除实体
              </button>
              <button
                v-if="detailTab === 'bindings'"
                type="button"
                class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
                @click="openCreateBinding"
              >
                <Plus class="h-3.5 w-3.5" />
                新增物理对象绑定
              </button>
            </div>
          </div>
        </div>

        <!-- 详情标签页：物理对象挂载 / 字段分组 -->
        <div class="flex flex-wrap items-center gap-1 rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-3.5 py-2 text-xs font-medium transition"
            :class="
              detailTab === 'bindings'
                ? 'bg-blue-600 text-white shadow-sm'
                : 'text-slate-600 hover:bg-slate-100'
            "
            @click="detailTab = 'bindings'"
          >
            <Boxes class="h-3.5 w-3.5" />
            物理对象挂载（1:N · 按数据源分桶）
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-3.5 py-2 text-xs font-medium transition"
            :class="
              detailTab === 'groups'
                ? 'bg-blue-600 text-white shadow-sm'
                : 'text-slate-600 hover:bg-slate-100'
            "
            @click="detailTab = 'groups'; void loadGroups(selectedEntity.entity_id)"
          >
            <Layers class="h-3.5 w-3.5" />
            字段分组（业务主题面）
            <span
              class="rounded-full px-1.5 py-0.5 text-[10px]"
              :class="detailTab === 'groups' ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-500'"
            >
              {{ groups.length }}
            </span>
          </button>
        </div>

        <!-- 物理对象挂载 -->
        <div
          v-if="detailTab === 'bindings' && (!selectedEntity.datasource_buckets || selectedEntity.datasource_buckets.length === 0)"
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
          v-for="bucket in detailTab === 'bindings' ? selectedEntity.datasource_buckets || [] : []"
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

        <!-- 字段分组（实体下业务主题面） -->
        <div v-if="detailTab === 'groups'" class="space-y-3">
          <div class="rounded-2xl border border-blue-200 bg-blue-50/70 px-4 py-3 text-xs leading-relaxed text-blue-800">
            <span class="font-semibold">字段分组定位：</span>
            仅用于业务分类与 AI 主题召回（RAG 主题面），绝不参与实体关系网图的 JOIN 连线拓扑。
          </div>
          <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
            <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3">
              <div>
                <div class="text-sm font-semibold text-slate-800">
                  字段分组列表
                  <span class="ml-1 text-xs font-normal text-slate-400">共 {{ groups.length }} 个</span>
                </div>
                <p class="mt-0.5 text-xs text-slate-500">
                  例如「基本信息 / 估值与持仓 / 风险指标」；维护分组名称、排序与检索触发词，删除分组时其下语义字段仅置为未分组。
                </p>
              </div>
              <button
                type="button"
                class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
                @click="openGroupModal()"
              >
                <Plus class="h-3.5 w-3.5" />
                新增字段分组
              </button>
            </div>
            <div v-if="groupsLoading" class="px-4 py-10 text-center text-sm text-slate-400">正在加载字段分组…</div>
            <div v-else-if="!groups.length" class="px-4 py-10 text-center text-sm text-slate-400">
              该实体暂无字段分组，点击「新增字段分组」创建业务主题分组
            </div>
            <div v-else class="divide-y divide-slate-100">
              <div
                v-for="group in groups"
                :key="group.group_id"
                class="flex flex-wrap items-start justify-between gap-3 px-4 py-3.5 hover:bg-slate-50/60"
              >
                <div class="min-w-0 flex-1">
                  <div class="flex flex-wrap items-center gap-2">
                    <span class="rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[10px] font-semibold text-slate-500">
                      #{{ group.sort_order }}
                    </span>
                    <h3 class="text-sm font-semibold text-slate-800">{{ group.group_name }}</h3>
                    <span class="font-mono text-[11px] text-blue-600">{{ group.group_id }}</span>
                  </div>
                  <p v-if="group.description" class="mt-1 text-xs text-slate-500">{{ group.description }}</p>
                  <div v-if="(group.trigger_keywords || []).length" class="mt-2 flex flex-wrap gap-1">
                    <span
                      v-for="word in group.trigger_keywords"
                      :key="word"
                      class="rounded-full border border-blue-100 bg-blue-50 px-2 py-0.5 text-[11px] text-blue-700"
                    >
                      {{ word }}
                    </span>
                  </div>
                  <div v-else class="mt-1.5 text-[11px] text-slate-400">未配置检索触发词</div>
                </div>
                <div class="flex shrink-0 items-center gap-2">
                  <button class="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:text-blue-700" @click="openGroupModal(group)">
                    编辑
                  </button>
                  <button class="rounded-lg border border-rose-200 bg-white px-2.5 py-1 text-xs font-medium text-rose-600 transition hover:bg-rose-50" @click="deleteGroup(group)">
                    删除
                  </button>
                </div>
              </div>
            </div>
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

    <!-- 业务实体新建 / 编辑弹窗 -->
    <div
      v-if="entityModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="entityModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ entityModal.mode === 'create' ? '新建业务实体' : '编辑业务实体' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="entityModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">实体编码（entity_id）*</label>
              <input
                v-model="entityModal.form.entity_id"
                :disabled="entityModal.mode === 'edit'"
                placeholder="例如 ent_product"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">实体名称 *</label>
              <input
                v-model="entityModal.form.entity_name"
                placeholder="例如 资管产品"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">所属业务域</label>
              <select
                v-model="entityModal.form.domain_id"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="">不归属业务域</option>
                <option v-for="domain in domains" :key="domain.domain_id" :value="domain.domain_id">
                  {{ domain.domain_name }}（{{ domain.domain_id }}）
                </option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">实体类型 *</label>
              <select
                v-model="entityModal.form.entity_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="MASTER">主数据（MASTER）</option>
                <option value="EVENT">事件（EVENT）</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">唯一业务键名称 *</label>
              <input
                v-model="entityModal.form.business_key_name"
                placeholder="例如 产品代码"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">业务键类型</label>
              <select
                v-model="entityModal.form.business_key_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="STRING">STRING</option>
                <option value="NUMBER">NUMBER</option>
                <option value="DATE">DATE</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">展示字段名称</label>
              <input
                v-model="entityModal.form.display_field_name"
                placeholder="例如 产品名称（可留空）"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div class="flex items-end">
              <label class="flex h-[38px] items-center gap-2 text-sm text-slate-700">
                <input
                  v-model="entityModal.form.is_active"
                  type="checkbox"
                  class="h-4 w-4 rounded border-slate-300 accent-blue-600"
                />
                启用该业务实体
              </label>
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">实体描述</label>
            <textarea
              v-model="entityModal.form.description"
              rows="3"
              placeholder="说明该业务实体的业务含义、主键形态与适用场景"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div v-if="entityModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ entityModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="entityModal.open = false">取消</button>
          <button :disabled="entityModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveEntity">
            {{ entityModal.saving ? '保存中…' : '保存业务实体' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 字段分组新建 / 编辑弹窗 -->
    <div
      v-if="groupModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="groupModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ groupModal.mode === 'create' ? '新增字段分组' : '编辑字段分组' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="groupModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">分组 ID（可留空自动生成）</label>
              <input
                v-model="groupModal.form.group_id"
                :disabled="groupModal.mode === 'edit'"
                placeholder="例如 grp_prod_val"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">分组名称 *</label>
              <input
                v-model="groupModal.form.group_name"
                placeholder="例如 估值与持仓"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">排序号</label>
              <input
                v-model.number="groupModal.form.sort_order"
                type="number"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">检索触发词（逗号分隔）</label>
              <input
                v-model="groupModal.form.trigger_keywords_text"
                placeholder="例如 估值, 净值, 持仓"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">分组说明</label>
            <textarea
              v-model="groupModal.form.description"
              rows="3"
              placeholder="说明该分组涵盖的业务属性范围（仅用于业务分类与 AI 主题召回，不参与连线）"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div class="rounded-xl border border-blue-200 bg-blue-50 px-3 py-2 text-[11px] leading-relaxed text-blue-800">
            字段分组仅用于业务分类与 AI 主题召回（RAG 主题面），绝不参与实体关系网图的 JOIN 拓扑连线。
          </div>
          <div v-if="groupModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ groupModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="groupModal.open = false">取消</button>
          <button :disabled="groupModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveGroup">
            {{ groupModal.saving ? '保存中…' : '保存字段分组' }}
          </button>
        </div>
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
