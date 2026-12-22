<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { Globe, Plus, RefreshCw, Wand2 } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import ModelingGuideDrawer from '@/components/ModelingGuideDrawer.vue'
import DomainWizardModal from '@/components/DomainWizardModal.vue'
import { api } from '@/api/client'
import type {
  DataObjectOut,
  DatasourceOut,
  DomainCreate,
  DomainOut,
  DomainUpdate,
  EdgeOut,
  EntityRecord,
  FieldPoolOut,
  MappingOut,
  RlsRuleOut,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const guideOpen = ref(false)

const domains = ref<DomainOut[]>([])
const entities = ref<EntityRecord[]>([])
const pools = ref<FieldPoolOut[]>([])
const datasources = ref<DatasourceOut[]>([])
const objects = ref<DataObjectOut[]>([])
const edges = ref<EdgeOut[]>([])
const mappings = ref<MappingOut[]>([])
const rlsRules = ref<RlsRuleOut[]>([])
const objectColumns = ref<Record<string, string[]>>({})
const loading = ref(false)
const wizardOpen = ref(false)

const entityCountByDomain = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = {}
  for (const entity of entities.value) {
    const domainId = entity.domain_id || ''
    if (!domainId) continue
    counts[domainId] = (counts[domainId] || 0) + 1
  }
  return counts
})

const poolCountByDomain = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = {}
  for (const pool of pools.value) {
    const domainId = pool.domain_id || 'dom_product'
    counts[domainId] = (counts[domainId] || 0) + 1
  }
  return counts
})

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

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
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

async function loadDomains(): Promise<void> {
  loading.value = true
  try {
    const [
      domainData,
      entityData,
      poolData,
      datasourceData,
      objectData,
      edgeData,
      mappingData,
      rlsRuleData,
    ] = await Promise.all([
      api.listDomains(),
      api.listAssetEntities(true),
      api.listPools(),
      api.listDatasources(),
      api.listObjects(),
      api.listEdges(),
      api.listMappings(),
      api.listRlsRules(),
    ])
    domains.value = domainData
    entities.value = entityData
    pools.value = poolData
    datasources.value = datasourceData
    objects.value = objectData
    edges.value = edgeData
    mappings.value = mappingData
    rlsRules.value = rlsRuleData
    await loadObjectColumns(objectData)
  } catch (error) {
    showToast(`加载业务域失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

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
    const basePayload = {
      domain_name: domainName,
      entity_name: domainModal.form.entity_name.trim(),
      description: domainModal.form.description.trim(),
      prompt_hints: domainModal.form.prompt_hints.trim(),
      status: domainModal.form.status,
    }
    if (domainModal.mode === 'create') {
      const payload: DomainCreate = { domain_id: domainId, ...basePayload }
      await api.createDomain(payload)
      showToast('业务域已创建，已同步至 AI 召回索引')
    } else {
      const payload: DomainUpdate = basePayload
      await api.updateDomain(domainId, payload)
      showToast('业务域已更新，已同步至 AI 召回索引')
    }
    domainModal.open = false
    await loadDomains()
  } catch (error) {
    domainModal.error = errorMessage(error)
  } finally {
    domainModal.saving = false
  }
}

async function deleteDomain(domain: DomainOut): Promise<void> {
  if (!window.confirm(`确认删除业务域「${domain.domain_name}」？关联 Few-Shot 样例将级联删除。`)) return
  try {
    await api.deleteDomain(domain.domain_id)
    showToast('业务域已删除')
    await loadDomains()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

watch(
  () => props.active,
  (active) => {
    if (active) void loadDomains()
  },
)

onMounted(() => {
  if (props.active) void loadDomains()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="业务域管理"
      description="维护业务域定义、实体范围与提示词提示，为业务实体归属、语义字段分组和问数路由提供统一业务域底座，变更后自动同步至 AI 召回索引。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        业务域 <span class="font-semibold text-slate-900">{{ domains.length }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700 disabled:opacity-50"
        :disabled="loading"
        @click="loadDomains"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新业务域
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 text-xs font-medium text-blue-700 shadow-sm transition hover:bg-blue-100"
        @click="wizardOpen = true"
      >
        <Wand2 class="h-3.5 w-3.5" />
        向导式快速初始化新业务域
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openDomainModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增业务域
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

    <div v-if="domains.length === 0" class="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-400">
      {{ loading ? '加载中…' : '暂无业务域' }}
    </div>

    <div v-else class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <article v-for="domain in domains" :key="domain.domain_id" class="rounded-2xl border border-slate-200 bg-white p-4 shadow-card">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div class="flex items-center gap-2">
            <div class="flex h-9 w-9 items-center justify-center rounded-xl bg-blue-50 text-blue-600">
              <Globe class="h-4 w-4" />
            </div>
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <h3 class="text-base font-semibold text-slate-900">{{ domain.domain_name }}</h3>
                <span class="rounded-md border border-blue-100 bg-blue-50 px-1.5 py-0.5 font-mono text-[11px] text-blue-600">
                  {{ domain.domain_id }}
                </span>
                <span
                  class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="domain.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                >
                  {{ domain.status }}
                </span>
              </div>
              <div v-if="domain.entity_name" class="mt-0.5 text-[11px] text-slate-500">
                主体名称：{{ domain.entity_name }}
              </div>
            </div>
          </div>
          <div class="flex items-center gap-2">
            <button class="text-xs font-medium text-blue-600 hover:text-blue-800" @click="openDomainModal(domain)">编辑</button>
            <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteDomain(domain)">删除</button>
          </div>
        </div>
        <div class="mt-3 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
          <span class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1">
            域下实体（只读）：<span class="font-semibold text-slate-700">{{ entityCountByDomain[domain.domain_id] || 0 }}</span>
          </span>
          <span class="rounded-lg border border-slate-200 bg-slate-50 px-2 py-1">
            域下语义字段（只读）：<span class="font-semibold text-slate-700">{{ poolCountByDomain[domain.domain_id] || 0 }}</span>
          </span>
        </div>
        <p class="mt-3 text-xs leading-relaxed text-slate-600">{{ domain.description || '暂无业务域描述' }}</p>
        <div class="mt-3 rounded-xl border border-slate-100 bg-slate-50 px-3 py-2 text-[11px] leading-relaxed text-slate-500">
          <span class="font-semibold text-slate-600">提示词提示：</span>{{ domain.prompt_hints || '-' }}
        </div>
      </article>
    </div>

    <!-- 业务域编辑弹窗 -->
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
                placeholder="例如 dom_product"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">业务域名称 *</label>
              <input
                v-model="domainModal.form.domain_name"
                placeholder="例如 产品域"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">主体名称</label>
              <input
                v-model="domainModal.form.entity_name"
                placeholder="例如 产品"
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
            <label class="mb-1 block text-xs font-medium text-slate-600">业务域描述</label>
            <textarea
              v-model="domainModal.form.description"
              rows="2"
              placeholder="说明该业务域覆盖的业务主题"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">提示词提示</label>
            <textarea
              v-model="domainModal.form.prompt_hints"
              rows="4"
              placeholder="补充该业务域的专业术语、代码形态与取数口径提示"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            ></textarea>
          </div>
          <div v-if="domainModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ domainModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="domainModal.open = false">取消</button>
          <button :disabled="domainModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveDomain">
            {{ domainModal.saving ? '保存中…' : '保存业务域' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 向导式快速初始化新业务域 -->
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
      @reload="loadDomains"
      @finished="loadDomains"
    />
  </section>
</template>
