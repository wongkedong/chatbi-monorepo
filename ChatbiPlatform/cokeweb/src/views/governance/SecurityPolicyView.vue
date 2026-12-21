<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { EyeOff, Plus, RefreshCw, ShieldCheck } from 'lucide-vue-next'
import PageHeader from '@/components/PageHeader.vue'
import { api } from '@/api/client'
import type {
  FieldPoolOut,
  FieldPoolUpdate,
  RlsRuleCreate,
  RlsRuleOut,
  RlsRuleUpdate,
} from '@/api/types'
import { showToast } from '@/composables/useToast'

const props = defineProps<{ active: boolean }>()

const activeTab = ref<'rls' | 'masking'>('rls')
const loading = ref(false)
const rlsRules = ref<RlsRuleOut[]>([])
const pools = ref<FieldPoolOut[]>([])

const MASKING_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'NONE', label: '不脱敏（NONE）' },
  { value: 'PHONE', label: '手机号（PHONE）' },
  { value: 'ID_CARD', label: '身份证（ID_CARD）' },
  { value: 'NAME', label: '姓名（NAME）' },
  { value: 'EMAIL', label: '邮箱（EMAIL）' },
  { value: 'HASH', label: '哈希（HASH）' },
]

const MASKING_LABEL: Record<string, string> = {
  NONE: '不脱敏',
  PHONE: '手机号',
  ID_CARD: '身份证',
  NAME: '姓名',
  EMAIL: '邮箱',
  HASH: '哈希',
}

const maskedPools = computed(() =>
  pools.value.filter((pool) => Boolean(pool.masking_rule) && pool.masking_rule !== 'NONE'),
)

const orderedPools = computed(() =>
  [...pools.value].sort((left, right) => {
    const leftMasked = left.masking_rule && left.masking_rule !== 'NONE' ? 0 : 1
    const rightMasked = right.masking_rule && right.masking_rule !== 'NONE' ? 0 : 1
    if (leftMasked !== rightMasked) return leftMasked - rightMasked
    return String(left.pool_id).localeCompare(String(right.pool_id))
  }),
)

const activeRlsCount = computed(
  () => rlsRules.value.filter((rule) => rule.is_active && rule.status === 'ACTIVE').length,
)

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function parseRoleListText(text: string): string[] {
  return Array.from(
    new Set(
      text
        .split(/[,，\n]/)
        .map((item) => item.trim().toUpperCase())
        .filter(Boolean),
    ),
  )
}

function maskingLabel(rule?: string | null): string {
  return MASKING_LABEL[String(rule || 'NONE').toUpperCase()] || String(rule || 'NONE')
}

async function loadAll(): Promise<void> {
  loading.value = true
  try {
    const [ruleData, poolData] = await Promise.all([api.listRlsRules(), api.listPools()])
    rlsRules.value = ruleData
    pools.value = poolData
  } catch (error) {
    showToast(`加载安全策略失败：${errorMessage(error)}`, 'error')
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

/* ----------------------------- RLS 行级权限规则 ----------------------------- */

const rlsModal = reactive({
  open: false,
  mode: 'create' as 'create' | 'edit',
  saving: false,
  error: '',
  form: {
    policy_key: '',
    policy_name: '',
    rule_name: '',
    filter_expr: 'dept_code IN (:allowed_values)',
    description: '',
    value_type: 'STRING',
    allow_bypass_roles_text: 'ADMIN',
    user_attr_key: 'allowed_dept_codes',
    status: 'ACTIVE',
    is_active: true,
  },
})

function openRlsModal(rule?: RlsRuleOut): void {
  rlsModal.error = ''
  if (rule) {
    rlsModal.mode = 'edit'
    rlsModal.form.policy_key = rule.policy_key
    rlsModal.form.policy_name = rule.policy_name || ''
    rlsModal.form.rule_name = rule.rule_name || ''
    rlsModal.form.filter_expr = rule.filter_expr || ''
    rlsModal.form.description = rule.description || ''
    rlsModal.form.value_type = rule.value_type || 'STRING'
    rlsModal.form.allow_bypass_roles_text = (rule.allow_bypass_roles || []).join(', ')
    rlsModal.form.user_attr_key = rule.user_attr_key || ''
    rlsModal.form.status = rule.status || 'ACTIVE'
    rlsModal.form.is_active = Boolean(rule.is_active)
  } else {
    rlsModal.mode = 'create'
    rlsModal.form.policy_key = ''
    rlsModal.form.policy_name = ''
    rlsModal.form.rule_name = ''
    rlsModal.form.filter_expr = 'dept_code IN (:allowed_values)'
    rlsModal.form.description = ''
    rlsModal.form.value_type = 'STRING'
    rlsModal.form.allow_bypass_roles_text = 'ADMIN'
    rlsModal.form.user_attr_key = 'allowed_dept_codes'
    rlsModal.form.status = 'ACTIVE'
    rlsModal.form.is_active = true
  }
  rlsModal.open = true
}

async function saveRlsRule(): Promise<void> {
  if (rlsModal.saving) return
  rlsModal.error = ''
  rlsModal.saving = true
  try {
    const form = rlsModal.form
    const policyKey = form.policy_key.trim()
    const ruleName = form.rule_name.trim() || form.policy_name.trim() || policyKey
    const policyName = form.policy_name.trim() || ruleName
    const filterExpr = form.filter_expr.trim()
    if (!policyKey) throw new Error('policy_key 不能为空')
    if (!filterExpr) throw new Error('filter_expr 不能为空')
    const payloadBase = {
      policy_name: policyName,
      rule_name: ruleName,
      filter_expr: filterExpr,
      description: form.description.trim(),
      value_type: form.value_type,
      allow_bypass_roles: parseRoleListText(form.allow_bypass_roles_text),
      user_attr_key: form.user_attr_key.trim() || null,
      status: form.status,
      is_active: form.is_active,
    }
    if (rlsModal.mode === 'create') {
      const payload: RlsRuleCreate = { policy_key: policyKey, ...payloadBase }
      await api.createRlsRule(payload)
      showToast('RLS 规则已创建，查询缓存已清空')
    } else {
      const payload: RlsRuleUpdate = payloadBase
      await api.updateRlsRule(policyKey, payload)
      showToast('RLS 规则已更新，查询缓存已清空')
    }
    rlsModal.open = false
    await loadAll()
  } catch (error) {
    rlsModal.error = errorMessage(error)
  } finally {
    rlsModal.saving = false
  }
}

async function deleteRlsRule(rule: RlsRuleOut): Promise<void> {
  if (!window.confirm(`确认删除 RLS 规则「${rule.rule_name || rule.policy_key}」？`)) return
  try {
    await api.deleteRlsRule(rule.policy_key)
    showToast('RLS 规则已删除')
    await loadAll()
  } catch (error) {
    showToast(`删除失败：${errorMessage(error)}`, 'error')
  }
}

/* ----------------------------- 敏感列脱敏前置策略 ----------------------------- */

const maskingModal = reactive({
  open: false,
  saving: false,
  error: '',
  form: {
    pool_id: '',
    pool_name: '',
    masking_rule: 'NONE',
    unmask_roles_text: '',
  },
})

function openMaskingModal(pool: FieldPoolOut): void {
  maskingModal.error = ''
  maskingModal.form.pool_id = pool.pool_id
  maskingModal.form.pool_name = pool.pool_name
  maskingModal.form.masking_rule = pool.masking_rule || 'NONE'
  maskingModal.form.unmask_roles_text = (pool.unmask_roles || []).join(', ')
  maskingModal.open = true
}

async function saveMaskingPolicy(): Promise<void> {
  if (maskingModal.saving) return
  maskingModal.error = ''
  maskingModal.saving = true
  try {
    const poolId = maskingModal.form.pool_id
    const payload: FieldPoolUpdate = {
      masking_rule: maskingModal.form.masking_rule || 'NONE',
      unmask_roles: parseRoleListText(maskingModal.form.unmask_roles_text),
    }
    await api.updatePool(poolId, payload)
    showToast(`字段「${maskingModal.form.pool_name || poolId}」脱敏策略已保存并生效`)
    maskingModal.open = false
    await loadAll()
  } catch (error) {
    maskingModal.error = errorMessage(error)
  } finally {
    maskingModal.saving = false
  }
}
</script>

<template>
  <section class="space-y-4">
    <PageHeader
      title="安全与权限策略"
      description="统一归口数据查询安全前置策略：RLS 行级权限规则在查询前注入过滤条件并 Fail-Closed；敏感列脱敏策略在结果返回前端与 NLG 之前确定性执行。"
    >
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-600 shadow-sm transition hover:text-blue-700"
        @click="loadAll"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'spin' : ''" />
        刷新策略
      </button>
    </PageHeader>

    <p class="text-xs leading-relaxed text-slate-500">
      本页集中管理 RLS 行级权限规则与敏感列脱敏前置策略，不再混杂在数据映射或数据资产配置中；策略变更后立即对后续问数查询生效。
    </p>

    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="inline-flex gap-1 rounded-2xl border border-slate-200 bg-white p-1.5 shadow-sm">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
          :class="
            activeTab === 'rls'
              ? 'bg-blue-600 text-white shadow-sm'
              : 'text-slate-600 hover:bg-slate-100'
          "
          @click="activeTab = 'rls'"
        >
          <ShieldCheck class="h-4 w-4" />
          RLS 行级权限规则
          <span
            class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
            :class="activeTab === 'rls' ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-500'"
          >
            {{ rlsRules.length }}
          </span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 whitespace-nowrap rounded-xl px-4 py-2 text-sm font-medium transition"
          :class="
            activeTab === 'masking'
              ? 'bg-blue-600 text-white shadow-sm'
              : 'text-slate-600 hover:bg-slate-100'
          "
          @click="activeTab = 'masking'"
        >
          <EyeOff class="h-4 w-4" />
          敏感列脱敏前置策略
          <span
            class="rounded-full px-1.5 py-0.5 text-[10px] font-semibold"
            :class="
              activeTab === 'masking' ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-500'
            "
          >
            {{ maskedPools.length }}
          </span>
        </button>
      </div>

      <button
        v-if="activeTab === 'rls'"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-xl bg-blue-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-blue-700"
        @click="openRlsModal()"
      >
        <Plus class="h-3.5 w-3.5" />
        新增 RLS 策略
      </button>
    </div>

    <!-- RLS 行级权限规则 -->
    <div
      v-if="activeTab === 'rls'"
      class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
    >
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            通用 RLS 策略列表
            <span class="ml-1 text-xs font-normal text-slate-400">
              共 {{ rlsRules.length }} 条（生效中 {{ activeRlsCount }} 条）
            </span>
          </div>
          <div class="mt-0.5 text-xs text-slate-500">
            查询前按当前用户属性注入过滤条件，Fail-Closed；规则变更后自动清空查询缓存。
          </div>
        </div>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">策略</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">过滤表达式</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">用户属性 / 值类型</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">免过滤角色</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">状态</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr
              v-for="rule in rlsRules"
              :key="rule.policy_key"
              class="align-top hover:bg-slate-50/60"
            >
              <td class="min-w-[180px] px-4 py-3">
                <div class="font-medium text-slate-800">
                  {{ rule.policy_name || rule.rule_name || rule.policy_key }}
                </div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ rule.policy_key }}</div>
                <div v-if="rule.description" class="mt-1 max-w-xs text-[11px] text-slate-500">
                  {{ rule.description }}
                </div>
              </td>
              <td class="min-w-[240px] px-4 py-3">
                <code
                  class="inline-block rounded-lg border border-indigo-100 bg-indigo-50 px-2 py-1 font-mono text-[11px] text-indigo-700"
                >
                  {{ rule.filter_expr }}
                </code>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <div class="font-mono text-[11px] text-slate-700">
                  {{ rule.user_attr_key || '-' }}
                </div>
                <div class="mt-0.5 text-[11px] text-slate-500">{{ rule.value_type }}</div>
              </td>
              <td class="min-w-[140px] px-4 py-3">
                <div
                  v-if="rule.allow_bypass_roles && rule.allow_bypass_roles.length"
                  class="flex flex-wrap gap-1"
                >
                  <span
                    v-for="role in rule.allow_bypass_roles"
                    :key="role"
                    class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600"
                  >
                    {{ role }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    rule.is_active && rule.status === 'ACTIVE'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-slate-100 text-slate-500'
                  "
                >
                  {{ rule.is_active && rule.status === 'ACTIVE' ? '生效中' : '未启用' }}
                </span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  class="mr-3 text-xs font-medium text-blue-600 hover:text-blue-800"
                  @click="openRlsModal(rule)"
                >
                  编辑
                </button>
                <button
                  class="text-xs font-medium text-rose-500 hover:text-rose-700"
                  @click="deleteRlsRule(rule)"
                >
                  删除
                </button>
              </td>
            </tr>
            <tr v-if="rlsRules.length === 0">
              <td colspan="6" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无 RLS 策略' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 敏感列脱敏前置策略 -->
    <div
      v-else
      class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-card"
    >
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 px-4 py-3.5">
        <div>
          <div class="text-sm font-semibold text-slate-800">
            敏感列脱敏前置策略
            <span class="ml-1 text-xs font-normal text-slate-400">
              已配置脱敏 {{ maskedPools.length }} / {{ pools.length }} 个字段
            </span>
          </div>
          <div class="mt-0.5 text-xs text-slate-500">
            字段池命中脱敏规则时在结果返回前端与 NLG 之前确定性脱敏；免脱敏角色可查看明文。
          </div>
        </div>
      </div>
      <div class="custom-scrollbar overflow-x-auto">
        <table class="min-w-full text-sm">
          <thead class="bg-slate-50 text-slate-600">
            <tr>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">语义字段</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">字段类型</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">脱敏规则</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-left font-medium">免脱敏角色</th>
              <th class="whitespace-nowrap px-4 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            <tr
              v-for="pool in orderedPools"
              :key="pool.pool_id"
              class="align-top hover:bg-slate-50/60"
            >
              <td class="min-w-[220px] px-4 py-3">
                <div class="font-medium text-slate-800">{{ pool.pool_name }}</div>
                <div class="mt-0.5 font-mono text-[11px] text-blue-600">{{ pool.pool_id }}</div>
                <div class="mt-0.5 text-[11px] text-slate-400">
                  {{ pool.scope_type === 'LOCAL_FIELD' ? '单表语义字段' : '跨表公共字段池' }}
                </div>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-xs text-slate-600">
                {{ pool.data_type || 'STRING' }}
              </td>
              <td class="whitespace-nowrap px-4 py-3">
                <span
                  class="inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    pool.masking_rule && pool.masking_rule !== 'NONE'
                      ? 'bg-amber-50 text-amber-700'
                      : 'bg-slate-100 text-slate-500'
                  "
                >
                  {{ maskingLabel(pool.masking_rule) }}
                </span>
              </td>
              <td class="min-w-[160px] px-4 py-3">
                <div
                  v-if="pool.unmask_roles && pool.unmask_roles.length"
                  class="flex flex-wrap gap-1"
                >
                  <span
                    v-for="role in pool.unmask_roles"
                    :key="role"
                    class="rounded-md bg-slate-100 px-1.5 py-0.5 text-[11px] text-slate-600"
                  >
                    {{ role }}
                  </span>
                </div>
                <span v-else class="text-xs text-slate-400">-</span>
              </td>
              <td class="whitespace-nowrap px-4 py-3 text-right">
                <button
                  class="text-xs font-medium text-blue-600 hover:text-blue-800"
                  @click="openMaskingModal(pool)"
                >
                  配置脱敏
                </button>
              </td>
            </tr>
            <tr v-if="orderedPools.length === 0">
              <td colspan="5" class="px-4 py-10 text-center text-sm text-slate-400">
                {{ loading ? '加载中…' : '暂无语义字段' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- RLS 策略弹窗 -->
    <div
      v-if="rlsModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="rlsModal.open = false"
    >
      <div
        class="fade-in custom-scrollbar max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl bg-white shadow-2xl"
      >
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">
            {{ rlsModal.mode === 'create' ? '新增 RLS 策略' : '编辑 RLS 策略' }}
          </h3>
          <button
            class="text-xl leading-none text-slate-400 hover:text-slate-600"
            @click="rlsModal.open = false"
          >
            &times;
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">策略 Key *</label>
              <input
                v-model="rlsModal.form.policy_key"
                :disabled="rlsModal.mode === 'edit'"
                placeholder="例如 rls_fund_manager"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25 disabled:bg-slate-100 disabled:text-slate-500"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">策略名称</label>
              <input
                v-model="rlsModal.form.policy_name"
                placeholder="例如 基金经理数据范围"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">规则名称</label>
              <input
                v-model="rlsModal.form.rule_name"
                placeholder="留空默认使用策略名称"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">用户属性 Key</label>
              <input
                v-model="rlsModal.form.user_attr_key"
                placeholder="例如 allowed_dept_codes"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">值类型</label>
              <select
                v-model="rlsModal.form.value_type"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="STRING">STRING</option>
                <option value="NUMBER">NUMBER</option>
              </select>
            </div>
            <div>
              <label class="mb-1 block text-xs font-medium text-slate-600">状态</label>
              <select
                v-model="rlsModal.form.status"
                class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              >
                <option value="ACTIVE">ACTIVE</option>
                <option value="INACTIVE">INACTIVE</option>
              </select>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                过滤表达式（filter_expr）*
              </label>
              <textarea
                v-model="rlsModal.form.filter_expr"
                rows="3"
                placeholder="例如：dept_code IN (:allowed_values)"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              ></textarea>
              <div class="mt-1 text-[11px] text-slate-500">
                使用 :allowed_values 占位符绑定当前用户属性；属性缺失或为空时按 Fail-Closed 拒绝查询。
              </div>
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">
                免过滤角色（逗号分隔，可留空）
              </label>
              <input
                v-model="rlsModal.form.allow_bypass_roles_text"
                placeholder="例如 ADMIN, RISK_MANAGER"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
            <div class="sm:col-span-2">
              <label class="mb-1 block text-xs font-medium text-slate-600">说明</label>
              <input
                v-model="rlsModal.form.description"
                placeholder="策略适用范围说明"
                class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
              />
            </div>
          </div>
          <div class="flex items-center gap-2">
            <input
              id="security-rls-active"
              v-model="rlsModal.form.is_active"
              type="checkbox"
              class="h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
            />
            <label for="security-rls-active" class="text-sm text-slate-700">启用该 RLS 策略</label>
          </div>
          <div
            v-if="rlsModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ rlsModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="rlsModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="rlsModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveRlsRule"
          >
            {{ rlsModal.saving ? '保存中…' : '保存 RLS 策略' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 脱敏策略弹窗 -->
    <div
      v-if="maskingModal.open"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-sm"
      @click.self="maskingModal.open = false"
    >
      <div class="fade-in w-full max-w-lg rounded-2xl bg-white shadow-2xl">
        <div class="flex items-center justify-between border-b border-slate-100 px-5 py-4">
          <h3 class="text-base font-semibold text-slate-900">配置敏感列脱敏策略</h3>
          <button
            class="text-xl leading-none text-slate-400 hover:text-slate-600"
            @click="maskingModal.open = false"
          >
            &times;
          </button>
        </div>
        <div class="space-y-4 p-5">
          <div>
            <div class="text-sm font-medium text-slate-800">
              {{ maskingModal.form.pool_name }}
            </div>
            <div class="mt-0.5 font-mono text-[11px] text-blue-600">
              {{ maskingModal.form.pool_id }}
            </div>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">脱敏规则</label>
            <select
              v-model="maskingModal.form.masking_rule"
              class="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            >
              <option
                v-for="option in MASKING_OPTIONS"
                :key="option.value"
                :value="option.value"
              >
                {{ option.label }}
              </option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-slate-600">
              免脱敏角色（逗号分隔，可留空）
            </label>
            <input
              v-model="maskingModal.form.unmask_roles_text"
              placeholder="例如 ADMIN, RISK_MANAGER"
              class="w-full rounded-lg border border-slate-300 px-3 py-2 text-sm focus:border-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500/25"
            />
            <div class="mt-1 text-[11px] text-slate-500">
              脱敏在结果返回前端与 NLG 之前确定性执行；命中的免脱敏角色可查看明文。
            </div>
          </div>
          <div
            v-if="maskingModal.error"
            class="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700"
          >
            {{ maskingModal.error }}
          </div>
        </div>
        <div class="flex justify-end gap-2 border-t border-slate-100 px-5 py-3.5">
          <button
            class="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm text-slate-600 hover:bg-slate-50"
            @click="maskingModal.open = false"
          >
            取消
          </button>
          <button
            :disabled="maskingModal.saving"
            class="rounded-xl bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-50"
            @click="saveMaskingPolicy"
          >
            {{ maskingModal.saving ? '保存中…' : '保存脱敏策略' }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
