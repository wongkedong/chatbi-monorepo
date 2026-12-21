<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { AlertTriangle, GitBranch, RefreshCw } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type {
  MappingDatasourceGroupRecord,
  MappingEntityBindingRefRecord,
  MappingObjectOverviewRecord,
  MappingOverviewRecord,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

type DialectFilter = 'ALL' | 'postgres' | 'mysql' | 'clickhouse'

const DIALECT_FILTERS: Array<{ value: DialectFilter; label: string }> = [
  { value: 'ALL', label: '全部数据源' },
  { value: 'postgres', label: 'PostgreSQL' },
  { value: 'mysql', label: 'MySQL' },
  { value: 'clickhouse', label: 'ClickHouse' },
]

const overview = ref<MappingOverviewRecord | null>(null)
const loading = ref(false)
const dialectFilter = ref<DialectFilter>('ALL')

const groups = computed<MappingDatasourceGroupRecord[]>(() => overview.value?.datasources || [])

const filteredGroups = computed<MappingDatasourceGroupRecord[]>(() => {
  if (dialectFilter.value === 'ALL') return groups.value
  return groups.value.filter((group) => String(group.dialect || '').toLowerCase() === dialectFilter.value)
})

const filteredObjectCount = computed(() =>
  filteredGroups.value.reduce((total, group) => total + (group.objects?.length || 0), 0),
)

const filteredOrphanCount = computed(() =>
  filteredGroups.value.reduce((total, group) => total + Number(group.orphan_count || 0), 0),
)

function dialectLabel(dialect?: string | null): string {
  const normalized = String(dialect || '').toLowerCase()
  if (normalized === 'postgres') return 'PostgreSQL'
  if (normalized === 'mysql') return 'MySQL'
  if (normalized === 'clickhouse') return 'ClickHouse'
  return dialect || '未知方言'
}

function dialectBadgeClass(dialect?: string | null): string {
  const normalized = String(dialect || '').toLowerCase()
  if (normalized === 'postgres') return 'border-sky-200 bg-sky-50 text-sky-700'
  if (normalized === 'mysql') return 'border-amber-200 bg-amber-50 text-amber-700'
  if (normalized === 'clickhouse') return 'border-violet-200 bg-violet-50 text-violet-700'
  return 'border-slate-200 bg-slate-50 text-slate-600'
}

function roleLabel(role?: string): string {
  if (role === 'ANCHOR') return 'ANCHOR 主表'
  if (role === 'SNAPSHOT') return 'SNAPSHOT 快照'
  if (role === 'WIDE_COPY') return 'WIDE_COPY 宽表'
  return String(role || '-')
}

function roleBadgeClass(role?: string): string {
  if (role === 'ANCHOR') return 'border-blue-200 bg-blue-50 text-blue-700'
  if (role === 'SNAPSHOT') return 'border-slate-200 bg-slate-100 text-slate-600'
  if (role === 'WIDE_COPY') return 'border-violet-200 bg-violet-50 text-violet-700'
  return 'border-slate-200 bg-slate-50 text-slate-500'
}

function healthLabel(status?: string | null): string {
  const normalized = String(status || 'UNKNOWN').toUpperCase()
  if (normalized === 'HEALTHY') return '健康'
  if (normalized === 'BROKEN') return '异常'
  if (normalized === 'DEGRADED') return '降级'
  if (normalized === 'UNKNOWN') return '未巡检'
  return status || '未知'
}

function healthBadgeClass(status?: string | null): string {
  const normalized = String(status || 'UNKNOWN').toUpperCase()
  if (normalized === 'HEALTHY') return 'bg-emerald-50 text-emerald-700'
  if (normalized === 'BROKEN') return 'bg-rose-50 text-rose-700'
  if (normalized === 'DEGRADED') return 'bg-amber-50 text-amber-700'
  return 'bg-slate-100 text-slate-500'
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function loadOverview(): Promise<void> {
  loading.value = true
  try {
    overview.value = await api.getMappingOverview()
  } catch (error) {
    showToast(`加载物理映射总览失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function bindingText(binding: MappingEntityBindingRefRecord): string {
  return `${roleLabel(binding.binding_role)} · ${binding.entity_name || binding.entity_id}`
}

function goBindEntity(row: MappingObjectOverviewRecord): void {
  window.dispatchEvent(
    new CustomEvent('chatbi:navigate', {
      detail: { key: 'assets-entities', objectId: row.obj_id },
    }),
  )
}

function goViewObject(row: MappingObjectOverviewRecord): void {
  window.dispatchEvent(
    new CustomEvent('chatbi:navigate', {
      detail: { key: 'mapping-objects', objectId: row.obj_id },
    }),
  )
}

onMounted(() => {
  if (props.active) void loadOverview()
})

watch(
  () => props.active,
  (active) => {
    if (active) void loadOverview()
  },
)
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="物理映射总览"
      description="按数据源 → 物理数据对象维度反查业务实体挂载、语义字段覆盖、标准字典关联与健康态，并自动识别未绑定实体的孤立物理对象。"
    >
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="loadOverview"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新映射
      </button>
    </PageHeader>

    <p class="text-xs leading-relaxed text-slate-500">
      数据映射管理聚焦物理库表层：下方按 PostgreSQL / MySQL / ClickHouse 筛选物理对象，清晰标记唯一 ANCHOR 主表、SNAPSHOT 快照与孤立表预警。
    </p>

    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-1.5 rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
        <button
          v-for="item in DIALECT_FILTERS"
          :key="item.value"
          type="button"
          class="inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition"
          :class="
            dialectFilter === item.value
              ? 'bg-blue-600 text-white shadow-sm'
              : 'text-slate-600 hover:bg-slate-100'
          "
          @click="dialectFilter = item.value"
        >
          {{ item.label }}
        </button>
      </div>

      <div class="flex flex-wrap items-center gap-2 text-xs">
        <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-slate-600">
          物理对象 <span class="font-semibold text-slate-900">{{ filteredObjectCount }}</span>
        </span>
        <span
          class="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 font-medium"
          :class="
            filteredOrphanCount > 0
              ? 'border-amber-200 bg-amber-50 text-amber-700'
              : 'border-emerald-200 bg-emerald-50 text-emerald-700'
          "
        >
          <AlertTriangle v-if="filteredOrphanCount > 0" class="h-3.5 w-3.5" />
          孤立对象 <span class="font-semibold">{{ filteredOrphanCount }}</span>
        </span>
      </div>
    </div>

    <div v-if="loading && !overview" class="rounded-2xl border border-slate-200 bg-white px-4 py-12 text-center text-sm text-slate-400">
      正在加载物理映射总览…
    </div>

    <div
      v-else-if="filteredGroups.length === 0"
      class="rounded-2xl border border-dashed border-slate-300 bg-white px-4 py-12 text-center text-sm text-slate-400"
    >
      当前筛选条件下暂无物理数据对象
    </div>

    <div v-else class="space-y-4">
      <div
        v-for="group in filteredGroups"
        :key="group.datasource_id"
        class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
          <div class="flex min-w-0 items-center gap-2.5">
            <div class="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-slate-100 text-slate-500">
              <GitBranch class="h-4 w-4" />
            </div>
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-2">
                <span class="truncate text-sm font-semibold text-slate-800">
                  {{ group.ds_name || group.datasource_id }}
                </span>
                <span class="font-mono text-[11px] text-slate-400">{{ group.datasource_id }}</span>
                <span
                  class="inline-flex rounded-full border px-2 py-0.5 text-[11px] font-medium"
                  :class="dialectBadgeClass(group.dialect)"
                >
                  {{ dialectLabel(group.dialect) }}
                </span>
              </div>
              <div class="mt-0.5 text-xs text-slate-500">
                物理对象 {{ group.objects?.length || 0 }} 个
                <span v-if="Number(group.orphan_count || 0) > 0" class="ml-2 text-amber-600">
                  其中孤立对象 {{ group.orphan_count }} 个
                </span>
              </div>
            </div>
          </div>

          <span
            v-if="Number(group.orphan_count || 0) > 0"
            class="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2.5 py-1 text-[11px] font-medium text-amber-700"
          >
            <AlertTriangle class="h-3.5 w-3.5" />
            存在未绑定实体的孤立物理对象
          </span>
        </div>

        <div class="custom-scrollbar overflow-x-auto">
          <table class="min-w-full text-sm">
            <thead class="bg-slate-50 text-slate-600">
              <tr>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">物理数据对象</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">绑定业务实体</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-center font-medium">语义字段数</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-center font-medium">字典数</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">健康态</th>
                <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-100">
              <tr
                v-for="row in group.objects || []"
                :key="row.obj_id"
                class="align-top hover:bg-slate-50/60"
                :class="row.is_orphan ? 'bg-amber-50/30' : ''"
              >
                <td class="min-w-[240px] px-4 py-3">
                  <div class="flex items-center gap-2">
                    <span class="font-medium text-slate-800">{{ row.obj_name || row.obj_id }}</span>
                    <span
                      v-if="row.is_orphan"
                      class="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-700"
                    >
                      <AlertTriangle class="h-3 w-3" />
                      孤立物理对象
                    </span>
                  </div>
                  <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ row.obj_id }}</div>
                  <div v-if="row.table_name" class="mt-0.5 text-[11px] text-slate-400">
                    物理表：{{ row.table_name }}
                  </div>
                </td>

                <td class="min-w-[240px] px-4 py-3">
                  <div
                    v-if="row.bound_entities && row.bound_entities.length"
                    class="flex flex-col gap-1.5"
                  >
                    <span
                      v-for="binding in row.bound_entities"
                      :key="`${binding.entity_id}-${binding.binding_role}-${binding.business_key_col}`"
                      class="inline-flex w-fit items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium"
                      :class="roleBadgeClass(binding.binding_role)"
                      :title="`业务键列：${binding.business_key_col}`"
                    >
                      {{ bindingText(binding) }}
                      <span class="font-mono text-[10px] opacity-70">
                        {{ binding.business_key_col }}
                      </span>
                    </span>
                  </div>
                  <div
                    v-else
                    class="inline-flex items-center gap-1 rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700"
                  >
                    <AlertTriangle class="h-3 w-3" />
                    未绑定任何业务实体
                  </div>
                </td>

                <td class="whitespace-nowrap px-4 py-3 text-center font-mono text-xs text-slate-700">
                  {{ row.semantic_field_count ?? 0 }}
                </td>
                <td class="whitespace-nowrap px-4 py-3 text-center font-mono text-xs text-slate-700">
                  {{ row.dictionary_count ?? 0 }}
                </td>
                <td class="whitespace-nowrap px-4 py-3">
                  <span
                    class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                    :class="healthBadgeClass(row.health_status)"
                  >
                    {{ healthLabel(row.health_status) }}
                  </span>
                </td>
                <td class="whitespace-nowrap px-4 py-3 text-right">
                  <button
                    v-if="row.is_orphan"
                    type="button"
                    class="inline-flex items-center rounded-lg border border-blue-200 bg-blue-50 px-2.5 py-1 text-xs font-medium text-blue-700 transition hover:bg-blue-100"
                    @click="goBindEntity(row)"
                  >
                    去绑定实体
                  </button>
                  <button
                    v-else
                    type="button"
                    class="text-xs font-medium text-slate-500 transition hover:text-blue-700"
                    @click="goViewObject(row)"
                  >
                    查看对象
                  </button>
                </td>
              </tr>
              <tr v-if="!group.objects || group.objects.length === 0">
                <td colspan="6" class="px-4 py-8 text-center text-sm text-slate-400">
                  该数据源下暂无物理数据对象
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
  </section>
</template>
