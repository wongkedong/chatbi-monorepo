<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { Database, Plus, RefreshCw } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type { DatasourceCreate, DatasourceOut, DatasourceUpdate } from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const datasources = ref<DatasourceOut[]>([])
const loading = ref(false)

const DEFAULT_DATASOURCE_PORTS: Record<string, number> = {
  postgres: 5432,
  mysql: 3306,
  clickhouse: 8123,
}

const DIALECT_LABELS: Record<string, string> = {
  postgres: 'PostgreSQL',
  mysql: 'MySQL',
  clickhouse: 'ClickHouse',
}

const testingDs = reactive<Record<string, boolean>>({})

const datasourceModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    ds_id: '',
    ds_name: '',
    dialect: 'postgres',
    host: '',
    port: 5432,
    database_name: '',
    username: '',
    password: '',
    extra_params_text: '{}',
    is_default: false,
    status: 'ACTIVE',
  },
})

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function dialectKey(dialect?: string | null): string {
  return String(dialect || 'postgres').trim().toLowerCase()
}

function dialectLabel(dialect?: string | null): string {
  const key = dialectKey(dialect)
  return DIALECT_LABELS[key] || key
}

function dialectBadgeClass(dialect?: string | null): string {
  const key = dialectKey(dialect)
  if (key === 'clickhouse') return 'border-amber-300 bg-amber-100 text-amber-900'
  if (key === 'mysql') return 'border-sky-200 bg-sky-50 text-sky-700'
  return 'border-slate-200 bg-slate-100 text-slate-600'
}

async function loadDatasources(): Promise<void> {
  loading.value = true
  try {
    datasources.value = await api.listDatasources()
  } catch (error) {
    showToast(`加载数据源失败：${errorMessage(error)}`, 'error')
  } finally {
    loading.value = false
  }
}

function onDatasourceDialectChange(): void {
  const nextPort = DEFAULT_DATASOURCE_PORTS[datasourceModal.form.dialect]
  if (nextPort) datasourceModal.form.port = nextPort
}

function openDatasourceModal(ds?: DatasourceOut): void {
  datasourceModal.error = ''
  if (ds) {
    datasourceModal.mode = 'edit'
    datasourceModal.form.ds_id = ds.ds_id
    datasourceModal.form.ds_name = ds.ds_name
    datasourceModal.form.dialect = ds.dialect || 'postgres'
    datasourceModal.form.host = ds.host
    datasourceModal.form.port = ds.port
    datasourceModal.form.database_name = ds.database_name
    datasourceModal.form.username = ds.username
    datasourceModal.form.password = ''
    datasourceModal.form.extra_params_text = JSON.stringify(ds.extra_params_json || {}, null, 2)
    datasourceModal.form.is_default = Boolean(ds.is_default)
    datasourceModal.form.status = ds.status || 'ACTIVE'
  } else {
    datasourceModal.mode = 'create'
    datasourceModal.form.ds_id = ''
    datasourceModal.form.ds_name = ''
    datasourceModal.form.dialect = 'postgres'
    datasourceModal.form.host = ''
    datasourceModal.form.port = 5432
    datasourceModal.form.database_name = ''
    datasourceModal.form.username = ''
    datasourceModal.form.password = ''
    datasourceModal.form.extra_params_text = '{}'
    datasourceModal.form.is_default = datasources.value.length === 0
    datasourceModal.form.status = 'ACTIVE'
  }
  datasourceModal.open = true
}

function parseExtraParams(text: string): Record<string, unknown> {
  const trimmed = text.trim()
  if (!trimmed) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('扩展参数不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('扩展参数必须为 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

async function saveDatasource(): Promise<void> {
  if (datasourceModal.saving) return
  datasourceModal.error = ''
  datasourceModal.saving = true
  try {
    const form = datasourceModal.form
    const dsId = form.ds_id.trim()
    const dsName = form.ds_name.trim()
    const host = form.host.trim()
    const databaseName = form.database_name.trim()
    const username = form.username.trim()
    if (!dsId) throw new Error('数据源 ID 不能为空')
    if (!dsName) throw new Error('数据源名称不能为空')
    if (!host) throw new Error('主机地址不能为空')
    if (!databaseName) throw new Error('数据库名不能为空')
    if (!username) throw new Error('用户名不能为空')
    if (datasourceModal.mode === 'create' && !form.password.trim()) {
      throw new Error('新建数据源时必须填写密码')
    }
    const port = Number(form.port)
    if (!Number.isFinite(port) || port < 1 || port > 65535) {
      throw new Error('端口必须在 1~65535 之间')
    }
    const extraParams = parseExtraParams(form.extra_params_text)
    if (datasourceModal.mode === 'create') {
      const payload: DatasourceCreate = {
        ds_id: dsId,
        ds_name: dsName,
        dialect: form.dialect,
        host,
        port,
        database_name: databaseName,
        username,
        password: form.password,
        extra_params_json: extraParams,
        is_default: form.is_default,
        status: form.status,
      }
      await api.createDatasource(payload)
      showToast('数据源已创建，凭证已使用 Fernet 加密落库')
    } else {
      const payload: DatasourceUpdate = {
        ds_name: dsName,
        dialect: form.dialect,
        host,
        port,
        database_name: databaseName,
        username,
        extra_params_json: extraParams,
        is_default: form.is_default,
        status: form.status,
      }
      if (form.password.trim()) payload.password = form.password
      await api.updateDatasource(dsId, payload)
      showToast('数据源已更新')
    }
    datasourceModal.open = false
    await loadDatasources()
  } catch (error) {
    datasourceModal.error = errorMessage(error)
  } finally {
    datasourceModal.saving = false
  }
}

async function testDatasource(ds: DatasourceOut): Promise<void> {
  if (testingDs[ds.ds_id]) return
  testingDs[ds.ds_id] = true
  try {
    const result = await api.testDatasource(ds.ds_id)
    if (result.success) {
      showToast(
        `「${ds.ds_name}」连通性测试通过：${result.message}${
          result.latency_ms !== null && result.latency_ms !== undefined
            ? `（${result.latency_ms} ms）`
            : ''
        }`,
      )
    } else {
      showToast(
        `「${ds.ds_name}」连通性测试失败：${result.message || result.error || '未知错误'}`,
        'error',
      )
    }
  } catch (error) {
    showToast(`连通性测试失败：${errorMessage(error)}`, 'error')
  } finally {
    testingDs[ds.ds_id] = false
  }
}

async function deleteDatasource(ds: DatasourceOut): Promise<void> {
  if (!window.confirm(`确认删除数据源「${ds.ds_name}」？关联数据对象将失去连接配置。`)) return
  try {
    await api.deleteDatasource(ds.ds_id)
    showToast('数据源已删除')
    await loadDatasources()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

watch(
  () => props.active,
  (active) => {
    if (active) void loadDatasources()
  },
)

onMounted(() => {
  if (props.active) void loadDatasources()
})
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="数据源管理"
      description="统一维护 PostgreSQL / MySQL / ClickHouse 物理数据源的连接配置、密码加密更新与只读连通性探针，为数据对象接入、物理列抽取与跨库方言路由提供底层连接底座。"
    >
      <span class="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-xs text-slate-600">
        数据源 <span class="font-semibold text-slate-900">{{ datasources.length }}</span>
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        :disabled="loading"
        @click="loadDatasources"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新数据源
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3.5 py-2 text-xs font-medium text-white shadow-sm transition hover:bg-blue-700"
        @click="openDatasourceModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增数据源
      </button>
    </PageHeader>

    <div class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div class="flex items-center gap-2">
          <Database class="h-4 w-4 text-blue-600" />
          <div>
            <div class="text-sm font-semibold text-slate-800">
              数据源列表
              <span class="ml-1 text-xs font-normal text-slate-400">共 {{ datasources.length }} 个</span>
            </div>
            <div class="mt-0.5 text-xs text-slate-500">
              密码使用 Fernet 加密落库，接口与界面均不回显明文；连通性测试仅执行只读探针。
            </div>
          </div>
        </div>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">数据源</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">连接地址</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">凭证</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr v-for="ds in datasources" :key="ds.ds_id" class="align-top hover:bg-slate-50/60">
              <td class="min-w-[200px] px-4 py-3">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="font-medium text-slate-800">{{ ds.ds_name }}</span>
                  <span
                    v-if="ds.is_default"
                    class="rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700"
                  >
                    默认
                  </span>
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ ds.ds_id }}</div>
                <span
                  class="mt-1 inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold"
                  :class="dialectBadgeClass(ds.dialect)"
                >
                  {{ dialectLabel(ds.dialect) }}
                </span>
              </td>
              <td class="min-w-[200px] px-4 py-3">
                <div class="font-mono text-[11px] text-slate-700">
                  {{ ds.host }}:{{ ds.port }} / {{ ds.database_name }}
                </div>
                <div class="mt-0.5 text-[11px] text-slate-500">用户：{{ ds.username }}</div>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span class="inline-flex rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                  已加密（不回显）
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="ds.status === 'ACTIVE' ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'"
                >
                  {{ ds.status }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  class="mr-3 text-xs font-medium text-emerald-600 hover:text-emerald-800 disabled:cursor-not-allowed disabled:opacity-50"
                  :disabled="testingDs[ds.ds_id]"
                  @click="testDatasource(ds)"
                >
                  {{ testingDs[ds.ds_id] ? '测试中…' : '连通性测试' }}
                </button>
                <button class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800" @click="openDatasourceModal(ds)">
                  编辑
                </button>
                <button class="text-xs font-medium text-rose-500 hover:text-rose-700" @click="deleteDatasource(ds)">
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="datasources.length === 0">
              <td colspan="5" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无数据源配置' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 数据源配置弹窗 -->
    <div
      v-if="datasourceModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="datasourceModal.open = false"
    >
      <div class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ datasourceModal.mode === 'create' ? '新增数据源' : '编辑数据源' }}
          </h3>
          <button class="text-xl leading-none text-slate-400 hover:text-slate-600" @click="datasourceModal.open = false">&times;</button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据源 ID *</label>
              <input
                v-model="datasourceModal.form.ds_id"
                :disabled="datasourceModal.mode === 'edit'"
                placeholder="例如 ds_default_pg"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据源名称 *</label>
              <input
                v-model="datasourceModal.form.ds_name"
                placeholder="例如 风控默认 PostgreSQL"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据库方言</label>
              <select
                v-model="datasourceModal.form.dialect"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
                @change="onDatasourceDialectChange"
              >
                <option value="postgres">PostgreSQL</option>
                <option value="mysql">MySQL</option>
                <option value="clickhouse">ClickHouse</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="datasourceModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">主机地址 *</label>
              <input
                v-model="datasourceModal.form.host"
                placeholder="例如 mysql-risk 或 127.0.0.1"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">端口 *</label>
              <input
                v-model.number="datasourceModal.form.port"
                type="number"
                min="1"
                max="65535"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">数据库名 *</label>
              <input
                v-model="datasourceModal.form.database_name"
                placeholder="例如 risk_db"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">用户名 *</label>
              <input
                v-model="datasourceModal.form.username"
                placeholder="只读账号"
                autocomplete="off"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                密码{{ datasourceModal.mode === 'create' ? ' *' : '（留空保持不变）' }}
              </label>
              <input
                v-model="datasourceModal.form.password"
                type="password"
                autocomplete="new-password"
                :placeholder="
                  datasourceModal.mode === 'edit'
                    ? '已加密存储，不回显；留空则保持原密码不变'
                    : '输入数据库密码，保存时使用 Fernet 加密落库'
                "
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
              <div class="mt-1 text-[11px] text-slate-500">
                编辑时不会回放或回显已有密码，仅在填写新密码时覆盖更新。
              </div>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">扩展参数（JSON 对象，可留空）</label>
              <textarea
                v-model="datasourceModal.form.extra_params_text"
                rows="3"
                placeholder='例如：{"connect_timeout": 5}'
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              ></textarea>
            </div>
          </div>
          <div
            v-if="datasourceModal.form.dialect === 'clickhouse'"
            class="flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] leading-relaxed text-amber-800"
          >
            <span class="mt-0.5 inline-flex rounded bg-amber-200/70 px-1 font-mono text-[10px] font-semibold text-amber-900">
              {{ datasourceModal.form.port || 8123 }}
            </span>
            <span>使用 ClickHouse HTTP 接口端口（默认 8123），请配置只读账号。</span>
          </div>
          <div class="flex items-center gap-2">
            <input
              id="ds-default"
              v-model="datasourceModal.form.is_default"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <label for="ds-default" class="text-sm text-slate-700">设为默认数据源</label>
          </div>
          <div v-if="datasourceModal.error" class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {{ datasourceModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50" @click="datasourceModal.open = false">取消</button>
          <button :disabled="datasourceModal.saving" class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50" @click="saveDatasource">
            {{ datasourceModal.saving ? '保存中…' : '保存数据源' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
